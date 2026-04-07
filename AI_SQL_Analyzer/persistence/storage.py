"""
AI_SQL_Analyzer/persistence/storage.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Group A — Storage layer.

Functions moved here from detect_issues.py:
    extract_json_object(text)
    _validate_ai_response(result)
    _get_severity_score(issue)
    store_incident(...)
    _record_alert_quality(...)
    validate_schema(...)

CIRCULAR IMPORT PREVENTION
───────────────────────────
This module must NOT import detect_issues.py.

Any function that previously read module-level globals from detect_issues.py
(CLAUDE_MODEL, connect_to_sql_server) now receives them as injected
callable arguments.  The proxy wrappers in detect_issues.py supply those
callables, so every existing call site in _run_analysis_loop, _run_demo_mode,
_run_date_range, and main() remains unchanged — they call the exact same
function names with the exact same argument lists they always have.

AI / NO-AI mode compatibility
──────────────────────────────
store_incident() is called in both modes.
  AI mode:    ai_analysis is real LLM JSON text.
  --no-ai:    ai_analysis is the hardcoded placeholder JSON string built
              in _run_analysis_loop.
In both cases extract_json_object + _validate_ai_response guarantee a
well-formed dict before the INSERT, so store_incident() itself is mode-agnostic.

_record_alert_quality() is also called in both modes:
  suppressed: confidence_score=None, incident_id=None
  fired (no-ai): confidence_score=0.0
  fired (ai):    confidence_score=validated float from _validate_ai_response
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Callable, Optional

import pandas as pd


# ── Schema constants ─────────────────────────────────────────────────────────
# Exact columns detect_issues.py inserts into and reads from dbo.Incidents.
# If the table exists but lacks any of these, storage silently fails and the
# cross-incident memory layer returns empty results — the system appears to
# work but loses its learning capability entirely.
_REQUIRED_INCIDENTS_COLS = {
    "created_at", "incident_type", "job_name",
    "current_duration", "baseline_duration",
    "root_cause", "confidence_score",
    "evidence", "recommended_actions", "ai_model",
    "event_start", "event_end",   # required for temporal correlation
}

_INCIDENTS_DDL = """
-- Run this once to create or repair the Incidents table:
IF OBJECT_ID('dbo.Incidents') IS NULL
BEGIN
    CREATE TABLE dbo.Incidents (
        id                  INT IDENTITY(1,1) PRIMARY KEY,
        created_at          DATETIME2(7) NOT NULL
                                CONSTRAINT DF_Incidents_created_at
                                DEFAULT SYSUTCDATETIME(),
        incident_type       VARCHAR(100)     NOT NULL,
        job_name            VARCHAR(200)     NULL,
        current_duration    FLOAT            NULL,
        baseline_duration   FLOAT            NULL,
        root_cause          NVARCHAR(500)    NULL,
        confidence_score    FLOAT            NULL,
        evidence            NVARCHAR(MAX)    NULL,
        recommended_actions NVARCHAR(MAX)    NULL,
        ai_model            VARCHAR(100)     NULL,
        -- Temporal correlation: when the underlying event started/ended
        -- Used by correlate_issues_by_time() and find_historical_patterns()
        event_start         DATETIME2(7)     NULL,
        event_end           DATETIME2(7)     NULL
    );
    CREATE INDEX IX_Incidents_job_created_at
        ON dbo.Incidents (job_name, created_at DESC);
    CREATE INDEX IX_Incidents_event_start
        ON dbo.Incidents (event_start DESC)
        WHERE event_start IS NOT NULL;
END

-- Migration: add columns to an existing Incidents table that pre-dates this change
IF NOT EXISTS (
    SELECT 1 FROM sys.columns
    WHERE object_id = OBJECT_ID('dbo.Incidents') AND name = 'event_start'
)
    ALTER TABLE dbo.Incidents ADD event_start DATETIME2(7) NULL;

IF NOT EXISTS (
    SELECT 1 FROM sys.columns
    WHERE object_id = OBJECT_ID('dbo.Incidents') AND name = 'event_end'
)
    ALTER TABLE dbo.Incidents ADD event_end DATETIME2(7) NULL;
"""


# ── Internal helper ──────────────────────────────────────────────────────────
def _audit() -> logging.Logger:
    """Return the ops_audit logger, initialising it once if needed."""
    logger = logging.getLogger("ops_audit")
    if not logger.handlers:
        h = logging.FileHandler("ops_audit.log")
        h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(h)
        logger.setLevel(logging.INFO)
    return logger


# ─────────────────────────────────────────────────────────────────────────────
# Pure functions — no DB, no globals, fully testable in isolation
# ─────────────────────────────────────────────────────────────────────────────

def extract_json_object(text: str) -> str:
    """
    Robustly extract the JSON object from the LLM's response.

    Handles four response shapes that occur in practice:
      1. Clean JSON:       {"root_cause": ...}
      2. Code-fenced JSON: ```json\\n{...}\\n```
      3. Prose + JSON:     "Based on the evidence: {...}"
      4. Truncated/empty:  returns safe fallback JSON (never raises)

    Strategy: strip code fences first, then locate the outermost { ... } pair.
    Falls back to a valid fallback JSON so callers never get a parse error
    from a malformed or empty model response.

    Called identically in AI mode and --no-ai mode.  In --no-ai mode the
    caller passes the hardcoded placeholder JSON string; this function
    validates it and returns it unchanged (it starts with '{' and parses).
    """
    _FALLBACK = json.dumps({
        "root_cause": "AI response could not be parsed — review ops_audit.log.",
        "confidence": 0.0,
        "evidence": ["Raw response was not valid JSON."],
        "recommended_actions": [
            "Re-run detect_issues.py and check ops_audit.log for the raw AI response."
        ],
    })

    if not text:
        return _FALLBACK
    t = text.strip()

    # Strip code fences (``` or ```json or ```JSON)
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rsplit("```", 1)[0].strip()

    # Already clean JSON — validate it parses before returning
    if t.startswith("{"):
        try:
            json.loads(t)
            return t
        except json.JSONDecodeError:
            pass  # fall through to bracket-scan

    # Find outermost { ... } (handles prose-prefixed responses)
    a = t.find("{")
    b = t.rfind("}")
    if a != -1 and b != -1 and b > a:
        candidate = t[a: b + 1]
        try:
            json.loads(candidate)
            return candidate
        except json.JSONDecodeError:
            pass

    # Nothing parseable found — log and return safe fallback
    _audit().warning(
        f"PARSE_FAILURE | extract_json_object received unparseable text (len={len(text)})"
    )
    return _FALLBACK


def _validate_ai_response(result: dict) -> dict:
    """
    Validate and sanitise the parsed AI response dict.

    The LLM is instructed to return {root_cause, confidence, evidence[],
    recommended_actions[]} but occasionally returns unexpected types or
    omits fields.  This function enforces the schema so store_incident()
    never crashes on a bad model response.

    Guarantees:
      root_cause          : str  (truncated to 500 chars)
      confidence          : float in [0.0, 1.0]
      evidence            : list[str]
      recommended_actions : list[str]

    Called identically in AI mode and --no-ai mode.
    In --no-ai mode the caller passes a pre-built dict with confidence=0
    and empty lists; this function validates it and returns it unchanged.
    """
    _a = _audit()

    def _str_list(val, field_name: str) -> list[str]:
        """Coerce val to a flat list of strings."""
        if isinstance(val, list):
            return [str(item) for item in val]
        if isinstance(val, str):
            _a.warning(f"AI_SCHEMA | {field_name} was str, expected list — wrapping")
            return [val]
        _a.warning(
            f"AI_SCHEMA | {field_name} missing or wrong type "
            f"({type(val).__name__}) — using []"
        )
        return []

    raw_rc   = result.get("root_cause", "")
    raw_conf = result.get("confidence", 0.0)
    raw_ev   = result.get("evidence")
    raw_act  = result.get("recommended_actions")

    # root_cause
    root_cause = (
        str(raw_rc).strip()[:500] if raw_rc
        else "AI did not provide a root cause."
    )

    # confidence — must be a float in [0.0, 1.0]
    # Heuristic: if value >= 2.0, treat as percentage (87 → 0.87).
    # Values in (1.0, 2.0) are ambiguous — clamp to 1.0.
    try:
        conf = float(raw_conf)
        if conf >= 2.0:
            conf = conf / 100.0
        conf = max(0.0, min(1.0, conf))
    except (TypeError, ValueError):
        _a.warning(
            f"AI_SCHEMA | confidence='{raw_conf}' not numeric — defaulting to 0.0"
        )
        conf = 0.0

    return {
        "root_cause":          root_cause,
        "confidence":          conf,
        "evidence":            _str_list(raw_ev,  "evidence"),
        "recommended_actions": _str_list(raw_act, "recommended_actions"),
    }


def _get_severity_score(issue: dict) -> Optional[int]:
    """
    Extract the maximum D8 severity_score from an issue's resource_df.
    Returns None for all other detectors (score concept does not apply).

    Pure function — reads only the issue dict, no DB, no globals.
    Works identically in AI mode and --no-ai mode.
    """
    if issue.get("issue_type") != "long_running_execution":
        return None
    resource_df = issue.get("resource_df")
    if resource_df is None or resource_df.empty:
        return None
    if "severity_score" not in resource_df.columns:
        return None
    return int(resource_df["severity_score"].max())


# ─────────────────────────────────────────────────────────────────────────────
# DB functions — receive connect_to_sql_server_fn as an injected callable
# so this module never imports detect_issues.py (no circular import).
# ─────────────────────────────────────────────────────────────────────────────

def store_incident(
    incident_type: str,
    job_name: str,
    current: float,
    baseline: float,
    ai_analysis: str,
    connect_to_sql_server_fn: Callable,
    get_claude_model_fn: Callable[[], str],
    event_start: Optional[datetime] = None,
    event_end: Optional[datetime] = None,
    target_id: Optional[int] = None,
) -> Optional[int]:
    """
    Save AI analysis to public.incidents (PostgreSQL repository).
    Returns the new incident id (int) on success, or None on failure.

    Parameters
    ──────────
    incident_type             : detector issue_type string
    job_name                  : SQL Agent job name or synthetic sentinel
    current / baseline        : duration values in seconds (floats)
    ai_analysis               : raw text from the LLM (AI mode) OR the
                                hardcoded placeholder JSON string (--no-ai mode)
    connect_to_sql_server_fn  : zero-arg callable → pyodbc connection
                                Kept for call-site compatibility; not used
                                post-migration (writes go to PostgreSQL).
    get_claude_model_fn       : zero-arg callable → model name string
    event_start / event_end   : optional datetime bounds for the underlying event
    target_id                 : explicit target_id from TargetContext.
                                When provided, skips ensure_target_registered().
                                When None (legacy callers), falls back to
                                ensure_target_registered() for backward compat.

    Phase 2 change: target_id is now an explicit parameter so that PostgreSQL
    targets are not silently attributed to the SQL Server target_id cached in
    the module-level _CACHED_TARGET_ID global.
    """
    # POST-MIGRATION: writes to PostgreSQL repository (not dbo.Incidents).
    # connect_to_sql_server_fn kept in signature for call-site compatibility.
    from AI_SQL_Analyzer.data_sources.repository import (
        store_incident as _repo_store, ensure_target_registered,
    )
    # Use explicit target_id when provided (Phase 2 multi-engine path).
    # Fall back to ensure_target_registered() for legacy callers that
    # do not yet pass target_id (Phase 1 backward compatibility).
    resolved_target_id = target_id if target_id is not None else ensure_target_registered()
    return _repo_store(
        target_id     = resolved_target_id,
        incident_type = incident_type,
        job_name      = job_name,
        current       = current,
        baseline      = baseline,
        ai_analysis   = ai_analysis,
        get_model_fn  = get_claude_model_fn,
        event_start   = event_start,
        event_end     = event_end,
    )


def _record_alert_quality(
    issue_type: str,
    job_name: str,
    action: str,
    suppression_reason: Optional[str],
    incident_id: Optional[int],
    confidence_score: Optional[float],
    severity_score: Optional[int],
    connect_to_sql_server_fn: Callable,
    target_id: Optional[int] = None,
) -> None:
    """
    Insert one row into public.alert_quality (PostgreSQL repository).

    Called for every issue evaluated — whether suppressed or fired.

    Parameters
    ──────────
    action                    : 'fired' or 'suppressed'
    connect_to_sql_server_fn  : injected zero-arg callable → pyodbc connection
                                Kept for signature compatibility; not used
                                post-migration.
    target_id                 : explicit target_id from TargetContext.
                                When provided, skips ensure_target_registered().
                                When None, falls back for backward compatibility.

    Phase 2 change: target_id explicit parameter prevents PostgreSQL alert
    quality records from being silently attributed to the SQL Server target.
    """
    # POST-MIGRATION: writes to PostgreSQL repository (not dbo.AlertQuality).
    # connect_to_sql_server_fn kept in signature for call-site compatibility.
    from AI_SQL_Analyzer.data_sources.repository import (
        record_alert_quality as _repo_record, ensure_target_registered,
    )
    resolved_target_id = target_id if target_id is not None else ensure_target_registered()
    _repo_record(
        target_id          = resolved_target_id,
        issue_type         = issue_type,
        job_name           = job_name,
        action             = action,
        suppression_reason = suppression_reason,
        incident_id        = incident_id,
        confidence_score   = confidence_score,
        severity_score     = severity_score,
    )


def validate_schema(connect_to_sql_server_fn: Callable) -> None:
    """
    Fail fast if dbo.Incidents is missing required columns.

    Called at startup before any detectors run.  If the table is absent or
    incomplete, prints the DDL needed to fix it and raises RuntimeError so
    the operator sees a clear actionable message rather than a silent failure
    buried inside a per-issue exception handler.

    Parameters
    ──────────
    connect_to_sql_server_fn : injected zero-arg callable → pyodbc connection
    """
    # POST-MIGRATION: validates PostgreSQL repository tables (not dbo.Incidents).
    # connect_to_sql_server_fn kept in signature for call-site compatibility.
    from AI_SQL_Analyzer.data_sources.repository import validate_repository_schema
    validate_repository_schema()
