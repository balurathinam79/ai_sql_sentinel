"""
AI_SQL_Analyzer/ai/client.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
AI client entry point.

WHAT CHANGED (vs original)
--------------------------
The original file instantiated anthropic.Anthropic() directly here and
contained all retry/logging logic inline.  That has been moved to
LLMClient (llm_client.py) so the same logic works for any provider.

This file now:
  1. Creates a single LLMClient instance (provider read from CLAUDE_PROVIDER
     env var, defaults to "anthropic" — zero behaviour change for existing deploys).
  2. Exposes _init_ai_client() and call_claude_with_retries() with IDENTICAL
     signatures to the original, so detect_issues.py needs no changes at all.

To switch providers at runtime:
    CLAUDE_PROVIDER=openai CLAUDE_MODEL=gpt-4o python detect_issues.py
"""

from __future__ import annotations
import os

from AI_SQL_Analyzer.ai.llm_client import LLMClient

# ── Module-level state (mirrors original interface) ───────────────────────────
# detect_issues.py reads `client` and `CLAUDE_MODEL` directly from this module,
# so we keep those names even though the real work happens inside LLMClient.
client: LLMClient | None = None
CLAUDE_MODEL: str = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-20250514")


def _init_ai_client() -> None:
    """
    Initialise the LLMClient singleton.
    Safe to call multiple times — returns immediately if already initialised.
    Raises EnvironmentError with a clear message if credentials are missing.
    """
    global client, CLAUDE_MODEL
    if client is not None:
        return
    client = LLMClient()          # provider + model from env vars
    CLAUDE_MODEL = client.model   # keep in sync for audit logging / storage


def call_claude_with_retries(
    *,
    client: LLMClient | None,    # noqa: F811  (shadows module var intentionally)
    model:  str,
    context: str,
    issue_type: str,
    job_name: str,
) -> str:
    """
    Identical signature to the original function — all call sites unchanged.

    Delegates to LLMClient.complete() which handles retries, back-off,
    audit logging, and provider dispatch in one place.
    """
    if client is None:
        # Initialise lazily if caller forgot to call _init_ai_client()
        _init_ai_client()
        import sys
        _client = sys.modules[__name__].client
    else:
        _client = client

    # model arg is kept for backward-compat but LLMClient already owns the model;
    # override only when caller explicitly passes a non-empty different value.
    if model and model != _client.model:
        _client.model = model

    return _client.complete(context, issue_type=issue_type, job_name=job_name)
