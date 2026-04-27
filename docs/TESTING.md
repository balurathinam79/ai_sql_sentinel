# AI SQL Analyzer — Test Suite Guide

## Overview

The test suite validates all pure-logic components of AI SQL Analyzer without
requiring a live SQL Server, PostgreSQL, or Anthropic API key. All 453 tests
are defined in the suite. 442 run without any credentials — the remaining 11
are end-to-end integration tests in `test_integration_demo.py` decorated with
`@unittest.skipUnless(ANTHROPIC_API_KEY, ...)` and skip automatically in CI
environments where the key is not set. Both counts are correct: 453 total,
442 without an API key.

---

## Directory Structure

```
AI_SQL_Analyzer/               ← main project
tests/
  __init__.py
  test_long_running.py         ← 69 tests: every D8 scoring branch at boundary
  test_detectors.py            ← 37 tests: D2/D4/D5/D6/D7 pattern detectors
  test_suppression.py          ← 40 tests: all 4 suppression rules
  test_detect_issues_helpers.py ← 27 tests: JSON parsing, AI validation, register_issue
  test_sanitization.py         ← 25 tests: PII sanitisation contracts
  test_preflight.py            ← 22 tests: env validation, migration list, data classes
  test_quality_metrics.py      ← 29 tests: quality scorecard computation
  test_correlation.py          ← 15 tests: time-overlap grouping, blocking window
  test_retrieval.py            ← 12 tests: runbook retrieval, similarity threshold
  test_integration_demo.py     ← 13 tests: end-to-end AI pipeline (skips without key)
  test_query_intelligence.py    ← D9: Signals A/B/C threshold bugs, Signal D (index pressure), cardinality + small table suppression — 47 tests
  test_tempdb_pressure.py       ← D10: all four signals (A/B/C/D) — spill, pagelatch, file capacity, net growth — 46 tests
  test_io_saturation.py         ← D11: file-stall + PAGEIOLATCH signals, exact threshold boundaries — 30 tests
  (pg_maintenance tests pending — D12/D13 test file not yet created)
  fixtures/
    demo_incidents.py          ← 7 synthetic incidents for --demo and integration tests
run_tests.py                   ← one-file runner (supports -k keyword filter)
```

All test files go in the `tests/` folder at the project root. `run_tests.py`
goes in the project root.

---

## Running Tests

### Run the full suite

```bash
# From the project root directory
python run_tests.py
# Expected: 453 tests, 0 failures
# Note: 11 integration tests in test_integration_demo.py are skipped
# automatically when ANTHROPIC_API_KEY is not set (442 run, 11 skipped).
```

### Run a specific test file

```bash
python -m unittest tests.test_long_running -v
python -m unittest tests.test_detectors -v
python -m unittest tests.test_suppression -v
python -m unittest tests.test_detect_issues_helpers -v
python -m unittest tests.test_sanitization -v
python -m unittest tests.test_correlation -v
python -m unittest tests.test_preflight -v
python -m unittest tests.test_quality_metrics -v
python -m unittest tests.test_retrieval -v
```

### Run tests matching a keyword

```bash
python run_tests.py -k sanitize
python run_tests.py -k detector
python run_tests.py -k preflight
python run_tests.py -k suppression
python run_tests.py -k quality
```

### End-to-end API integration test (requires key, makes real API calls)

```powershell
# PowerShell (Windows)
$env:ANTHROPIC_API_KEY = "sk-ant-YOUR_KEY"
python -m unittest tests.test_integration_demo -v
```

```bash
# Linux / macOS
ANTHROPIC_API_KEY=sk-ant-YOUR_KEY python -m unittest tests.test_integration_demo -v
```

---

## Requirements

- Python 3.10+ (already required by the project)
- `pandas` (already in `requirements.txt`)
- No database connection needed
- No Anthropic API key needed for the 412 non-integration tests

The test suite stubs `pyodbc`, `psycopg2`, and `anthropic` at the `sys.modules`
level before import, so these do not need to be installed in your test environment.

---

## What Each Test File Covers

### `test_long_running.py` — 69 tests

Every scoring branch in `_score_session()` at exact boundary values. Tests are in
`AI_SQL_Analyzer/detectors/long_running.py`.

| Class | Scenarios |
|---|---|
| `TestScoringConstants` | All 11 scoring constants exist and have correct values |
| `TestElapsedTiers` | WARNING and CRITICAL tiers are mutually exclusive; `>=` not `>` |
| `TestBlockingSignals` | `blocking_session_id`, `is_blocking_others`, `open_transaction_count` |
| `TestWaitTypes` | Every CRITICAL and ELEVATED wait type; BENIGN types score zero |
| `TestResourceSignals` | `logical_reads`, `cpu_time`, `writes` thresholds |
| `TestMaintenancePenalty` | All maintenance commands receive −2 |
| `TestSeverityThresholds` | Exact boundary: score 3 = WARNING, score 5 = CRITICAL |
| `TestRealisticScenarios` | SPID 72 (score=9), BACKUP blocking (score=3), memory starvation |

### `test_detectors.py` — 37 tests

All single-signal pattern functions for Detectors 2, 4, 5, 6, 7 — "should fire" AND "should NOT fire".
Detectors 9, 10, and 11 each have their own dedicated test files because they have multiple
independent signals with separate thresholds.

| Class | Function | Key scenarios |
|---|---|---|
| `TestBlockingDetector` | `detect_refresh_contention_pattern` | LCK_M_* wait types, blocking_session_id, null handling |
| `TestMemoryPressureDetector` | `detect_memory_pressure_pattern` | Active waiters, >92% RAM, exact boundary |
| `TestCpuPressureDetector` | `detect_cpu_pressure_pattern` | Avg >80%, max >95%, 5-sample minimum |
| `TestCdcLogPressureDetector` | `detect_cdc_log_pressure_pattern` | STUCK_ACTIVE/COMPLETED/IDLE_HOLDING, >5ms |
| `TestDeadlockDetector` | `detect_deadlock_pattern` | None, empty, one, many deadlocks |

### `test_suppression.py` — 40 tests

All 4 suppression rules in both suppression and pass-through directions.

- Maintenance window including midnight-crossing (22:00–02:00)
- Known slow jobs — case-insensitive, job-scoped detectors only
- Cooldown — exact boundary (120-min window with 119-min elapsed = not suppressed)
- Minimum threshold floor for D1 and D8

### `test_detect_issues_helpers.py` — 27 tests

Tests proxy wrappers on `detect_issues.py` whose implementations now live in
`AI_SQL_Analyzer/persistence/storage.py` and `AI_SQL_Analyzer/knowledge_base/incident_memory.py`.
The proxy wrappers are called through `_DI = detect_issues` — confirming the
proxy chain works end-to-end without touching test code.

| Class | Tests |
|---|---|
| `TestExtractJsonObject` | Clean JSON, backtick-fenced, prose-prefixed, empty/None fallback |
| `TestSummarizeJobMemory` | Empty, count, job name, type distribution, confidence, truncation |
| `TestSummarizeThisRun` | Empty, single, multiple, capped at 10 |
| `TestRegisterIssue` | Required keys, None defaults, timestamps, memory placeholders |

### `test_sanitization.py` — 25 tests

PII sanitisation contracts in `AI_SQL_Analyzer/ai/sanitization.py`.

- SHA256 hash consistency — same login produces same hash across calls
- Host name replacement
- Program name masking with server identifier regex
- Deadlock query truncation at 80 chars
- Server context column allow-list
- `MASK_DB_NAMES=true` hashing

### `test_preflight.py` — 22 tests

`preflight_setup.py` data structures, env var validation, migration safety.

- `CheckResult` and `PreflightReport` data classes
- Missing required vars, sa login rejection
- `--no-ai` flag makes Anthropic vars warnings not failures
- Migration file list: 007 excluded, 006 first, all files exist on disk, no duplicates

### `test_quality_metrics.py` — 29 tests

Quality scorecard computation in `AI_SQL_Analyzer/quality/metrics.py`.

- Suppression rate at zero, partial, and 100%
- Mean confidence per detector type
- Precision with and without operator feedback
- Repeat offenders threshold
- Detector inactivity flag
- Graceful degradation on empty tables

### `test_correlation.py` — 15 tests

Time-overlap grouping and blocking window scoping.

- Union-find: overlapping windows merged, non-overlapping separated
- Transitive grouping (A overlaps B, B overlaps C → same group)
- Blocking window with UTC offset correction
- Historical pattern query types

### `test_retrieval.py` — 12 tests

pgvector similarity search with mocked PostgreSQL and embedding model.

- Empty/whitespace description returns `[]`
- Similarity floor: below 0.40 excluded
- List runbook types generate SQL `IN (...)` clause
- Unknown issue type searches all runbooks
- Postgres down → returns `[]` gracefully
- `top_k` passed through to SQL `LIMIT`

### `test_query_intelligence.py` — D9 tests

All three Detector 9 signals with threshold boundary tests. Updated for v3.3.1 bug fixes (see TestConstants and TestTopResourceSignal for key changes).

| Class | Scenarios |
|---|---|
| `TestMissingIndexSignal` | Impact score at threshold (999,999 → no fire, 1,000,000 → fire), empty DataFrame, missing columns |
| `TestPlanInstabilitySignal` | Plan count boundary (2 plans → no fire, 3 → fire), variance ratio (9.9× → no fire, 10.0× → fire), min executions gate |
| `TestTopResourceSignal` | Returns top N rows, empty plan cache, system query exclusion |
| `TestDetectPattern` | All three empty → False, A only → True, B only → True, C only → True, all three → True |
| `TestBuildDescription` | Each signal produces correct summary text, all-empty returns default message |
| `TestGracefulDegradation` | DB connection failure returns all-empty dict; Query Store absent → Signal B empty, A+C still run; model load failure → Signal B empty |

### `test_tempdb_pressure.py` — D10 tests

All four signals with exact threshold boundary tests. Two new test classes (`TestSignalC`, `TestSignalD`) and two new fixture functions (`_file_space_df`, `_net_growth_df`) added in v3.8.0.

| Class | Scenarios |
|---|---|
| `TestConstants` | All five threshold constants exist with correct values and types (`SESSION_TEMPDB_MB_THRESHOLD`, `VERSION_STORE_MB_CRITICAL`, `PAGELATCH_WAITER_THRESHOLD`, `TEMPDB_FILE_PCT_CRITICAL`, `NET_GROWTH_MB_THRESHOLD`) |
| `TestSignalA` | Session above threshold triggers; version store at/below critical; None input safe |
| `TestSignalB` | Exactly PAGELATCH_WAITER_THRESHOLD triggers; one below does not; None input safe |
| `TestSignalC` | File at 85% triggers; file above 85% triggers; empty df (below threshold) does not fire; None safe; multiple files triggers |
| `TestSignalD` | Net growth at 100MB triggers; above threshold triggers; empty df does not fire; None safe; multiple sessions triggers |
| `TestDetectPattern` | All empty → False; Signal A alone → True; Signal B alone → True; Signal C alone → True; Signal D alone → True; all four → True; all empty including new args → False |
| `TestBuildDescription` | Session count, version store, pagelatch, file capacity (with 1101 mention), net accumulation each appear correctly; all four signals pipe-separated (3 pipes); None safe with new args |

### `test_io_saturation.py` — D11 tests

Signal A tests cover both read-stall and write-stall thresholds independently, including exact boundary values.

| Class | Scenarios |
|---|---|
| `TestConstants` | All four threshold constants exist with correct values and types |
| `TestSignalA` | Read stall at/above/below threshold; write stall at/above/below threshold; multiple files one exceeds; None safe |
| `TestSignalB` | Exactly PAGEIOLATCH_WAITER_THRESHOLD triggers; one below does not; None safe |
| `TestDetectPattern` | Both empty → False; Signal A alone; Signal B alone; both signals |
| `TestBuildDescription` | Stalled file count, worst DB name, PAGEIOLATCH count; healthy files silent; None safe |

### `test_query_intelligence.py` — D9 tests (47 tests — updated for Signal D/E and v3.9.0 cardinality)

| Class | Scenarios |
|---|---|
| `TestConstants` | `MISSING_INDEX_IMPACT_THRESHOLD` = 100_000; `HIGH_AVG_READS` = 50_000; `MIN_TABLE_ROWS_FOR_INDEX` = 1_000 |
| `TestMissingIndexSignal` | Impact score at threshold; table name, row count, cardinality_warning in description; low-cardinality flag appended when YES; count in description |
| `TestPlanInstabilitySignal` | Plan count boundary, variance ratio, execution count gate |
| `TestTopResourceSignal` | Signal C threshold-gated (HIGH_AVG_READS); exact boundary; below threshold silent |
| `TestDetectPattern` | All empty → False; A/B/C/D each alone → True; all four → True |
| `TestBuildDescription` | Each signal contributes correct clause; pipe-separated; all-empty default |
| `TestSignalDIndexPressure` | Signal D alone fires; None default backward compat; empty DF does not fire |
|  | Below CONFIDENCE_THRESHOLD does not fire; at threshold fires; combined with A/B/C |
|  | Description includes Signal D content; 3-arg backward compat unchanged |
| `TestGracefulDegradation` | Connection failure; missing columns; Query Store absent |

### `test_integration_demo.py` — 13 tests

End-to-end pipeline tests against 7 demo fixtures.

**Tests that run without API key (`TestDemoWithoutAI`):**
- All 7 fixtures load cleanly
- Every fixture has all required keys
- Demo incidents cover all 7 detector issue types
- D8 fixture has pre-scored `severity_score` column (score ≥ 5 = CRITICAL)
- Demo incidents use sanitised login format (`user_a1b2c3d4`)

**Tests that require `ANTHROPIC_API_KEY` (skipped otherwise):**
- Real API call per incident → valid JSON → passes `_validate_ai_response()`
- `root_cause`: non-empty str ≤ 500 chars
- `confidence`: float in [0.0, 1.0]
- `evidence`: non-empty list of strings
- `recommended_actions`: non-empty list of strings
- At most 2 of 7 incidents below confidence floor 0.60

---

## Design Decisions

### Proxy wrappers confirmed end-to-end

`test_detect_issues_helpers.py` calls `_DI.extract_json_object`, `_DI._validate_ai_response`,
`_DI.summarize_job_memory`, and `_DI.summarize_this_run` on the `detect_issues` module directly.
After the Group A/B refactor, these are thin proxy wrappers. The tests confirm the proxy chain
works identically to the previous direct implementations — no test code was changed.

### No external test framework

Python's built-in `unittest` module is used throughout. No `pytest` required.
`pytest` is fully compatible: `pytest tests/` works if preferred.

### External dependencies stubbed, not skipped

Tests stub `pyodbc`, `psycopg2`, and `anthropic` in `sys.modules` before import.
This is safer than marking tests as "skip if not installed" — it ensures the import
paths and function signatures are validated in every environment.

---

## Adding New Tests

### For a new detector

If the detector has a simple Boolean pattern function (like D2, D4, D5, D6, D7, D8),
add a `TestMyDetector(unittest.TestCase)` class to `test_detectors.py`.

If the detector has multiple signals and threshold combinations (like D9), create a
dedicated `test_<detector_name>.py` file. See `test_query_intelligence.py` as the
reference pattern. Always test exact threshold boundaries — `>=1_000_000` not `>999_999`
or `>1_000_000` — boundary errors are the most common test gap.

### For a function moved to a package module (Group A or B pattern)

1. The proxy wrapper in `detect_issues.py` preserves the name.
2. Test through `_DI.function_name()` as before.
3. Optionally add direct tests in a new file that imports from the package module.

### For a new migration file

Add a test in `test_preflight.py → TestMigrationFiles` asserting the new file is in
`MIGRATION_FILES`. The existing `test_all_files_exist_on_disk` will automatically verify
that the SQL file exists at `database/sqlserver/`.

---

## Exit Codes

| Code | Meaning |
|---|---|
| `0` | All tests passed |
| `1` | One or more tests failed or errored |

Compatible with GitHub Actions, Azure DevOps, Jenkins, and any CI system that checks exit codes.

```yaml
# GitHub Actions example
- name: Run unit tests
  run: python run_tests.py
  working-directory: ./path/to/project
```
