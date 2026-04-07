"""
AI_SQL_Analyzer/ai/llm_client.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Provider-agnostic LLM client.

WHY THIS EXISTS
---------------
The original code called anthropic.Anthropic() directly in client.py.
That works today, but switching providers requires touching every call site.

This module introduces a thin LLMClient abstraction:

    llm = LLMClient(provider="anthropic")   # default — reads CLAUDE_PROVIDER env
    llm = LLMClient(provider="openai")      # future — just change one line
    text = llm.complete(prompt, issue_type="job_slowdown", job_name="ETL")

All retry logic, audit logging, and error normalisation live here once.
client.py delegates to LLMClient so all existing call sites are unchanged.

ADDING A NEW PROVIDER
---------------------
1. Add a _complete_<provider>() method below.
2. Register it in the dispatch dict inside complete().
3. Done — no other files change.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any


def _get_audit_logger() -> logging.Logger:
    audit = logging.getLogger("ops_audit")
    if not audit.handlers:
        h = logging.FileHandler("ops_audit.log")
        h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        audit.addHandler(h)
        audit.setLevel(logging.INFO)
    return audit


def _fallback(reason: str, detail: str) -> str:
    """Return a valid JSON fallback string when the AI call fails completely."""
    return json.dumps({
        "root_cause": f"AI analysis unavailable ({reason})",
        "confidence": 0.0,
        "evidence": [detail],
        "recommended_actions": [
            "Review DMV evidence manually",
            "Re-run once connectivity / quota is restored",
        ],
    })


class _RetryableError(Exception):
    """Transient network or connection error — safe to retry."""

class _RateLimitError(Exception):
    """Provider rate-limit hit — wait before retry."""


class LLMClient:
    """
    Provider-agnostic LLM completion wrapper.

    Usage
    -----
        llm = LLMClient()                          # provider from CLAUDE_PROVIDER env
        llm = LLMClient(provider="anthropic")      # explicit
        llm = LLMClient(provider="openai")         # future provider
        text = llm.complete(prompt, issue_type=..., job_name=...)

    Configuration (.env)
    --------------------
        CLAUDE_PROVIDER=anthropic     # or openai
        CLAUDE_MODEL=claude-sonnet-4-20250514
        ANTHROPIC_API_KEY=sk-ant-...
        OPENAI_API_KEY=sk-...         # only if provider=openai
    """

    _DEFAULTS = {
        "anthropic": "claude-sonnet-4-20250514",
        "openai":    "gpt-4o",
    }

    def __init__(
        self,
        provider: str | None = None,
        model:    str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.provider    = (provider or os.getenv("CLAUDE_PROVIDER", "anthropic")).lower()
        self.model       = model or os.getenv("CLAUDE_MODEL", self._DEFAULTS.get(self.provider, ""))
        self.max_retries = max_retries
        self._backend: Any = None   # lazy-init on first call

        if self.provider not in self._DEFAULTS:
            raise ValueError(
                f"Unsupported provider: '{self.provider}'. "
                f"Supported: {list(self._DEFAULTS)}"
            )

    # ── Public ────────────────────────────────────────────────────────────────

    def complete(
        self,
        prompt:     str,
        *,
        issue_type: str = "unknown",
        job_name:   str = "unknown",
    ) -> str:
        """
        Send prompt to the LLM, return the text response.
        Retries with exponential back-off. Never raises — returns fallback JSON on failure.
        """
        self._ensure_backend()
        audit = _get_audit_logger()

        dispatch = {
            "anthropic": self._complete_anthropic,
            "openai":    self._complete_openai,
        }
        impl = dispatch[self.provider]

        for attempt in range(self.max_retries):
            try:
                text, in_tok, out_tok = impl(prompt)
                # CHANGE 4: log token counts + estimated cost so operators can
                # monitor API spend without needing a separate billing dashboard.
                # Rates (USD per 1M tokens) sourced from provider pricing pages;
                # update _COST_PER_1M if your model or pricing tier changes.
                _COST_PER_1M = {
                    # (input_rate, output_rate)
                    "claude-sonnet-4-20250514": (3.00, 15.00),
                    "claude-opus-4-20250514":   (15.00, 75.00),
                    "claude-haiku-4-5-20251001": (0.80, 4.00),
                    "gpt-4o":                   (5.00, 15.00),
                    "gpt-4o-mini":              (0.15, 0.60),
                }
                rates = _COST_PER_1M.get(self.model, (3.00, 15.00))
                try:
                    cost_usd = (
                        (float(in_tok)  / 1_000_000) * rates[0] +
                        (float(out_tok) / 1_000_000) * rates[1]
                    )
                    cost_str = f"${cost_usd:.4f}"
                except (TypeError, ValueError):
                    cost_str = "n/a"

                audit.info(
                    f"API_CALL OK | provider={self.provider} | model={self.model} "
                    f"| issue={issue_type} | job={job_name} "
                    f"| in_tokens={in_tok} | out_tokens={out_tok} "
                    f"| est_cost_usd={cost_str}"
                )
                return text

            except _RetryableError as exc:
                wait = 2 ** attempt
                if attempt < self.max_retries - 1:
                    print(f"    ⚠️  API connection error (attempt {attempt+1}/{self.max_retries}), retrying in {wait}s…")
                    audit.warning(f"API_RETRY | attempt={attempt+1} | reason={exc}")
                    time.sleep(wait)
                else:
                    audit.error(f"API_FAILED | reason={exc} | issue={issue_type}")
                    return _fallback("connection error", str(exc))

            except _RateLimitError:
                wait = 10
                if attempt < self.max_retries - 1:
                    print(f"    ⚠️  Rate limit — waiting {wait}s…")
                    audit.warning(f"RATE_LIMIT | attempt={attempt+1} | issue={issue_type}")
                    time.sleep(wait)
                else:
                    audit.error(f"RATE_LIMIT_EXHAUSTED | issue={issue_type}")
                    return _fallback("rate limit", "Upgrade API plan or reduce request frequency")

            except Exception as exc:
                audit.error(f"API_UNEXPECTED | type={type(exc).__name__} | issue={issue_type}")
                print(f"    ❌ Unexpected error calling AI ({self.provider}): {type(exc).__name__}: {exc}")
                return _fallback("unexpected error", f"{type(exc).__name__}: {exc}")

        return _fallback("max retries exceeded", "All attempts failed")

    # ── Provider implementations ──────────────────────────────────────────────

    def _ensure_backend(self) -> None:
        if self._backend is not None:
            return
        if self.provider == "anthropic":
            try:
                import anthropic as sdk
            except ImportError:
                raise EnvironmentError("anthropic package not installed. Run: pip install anthropic")
            # OWASP A02 — Credentials MUST come from the environment only.
            # Never pass a key literal here.  Set ANTHROPIC_API_KEY in your
            # shell, CI secret store, or .env (which is git-ignored).
            key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
            if not key:
                raise EnvironmentError(
                    "ANTHROPIC_API_KEY is not set.\n"
                    "  Option 1 (local):  add ANTHROPIC_API_KEY=sk-ant-... to .env\n"
                    "  Option 2 (CI/CD):  set it as a repository secret or pipeline variable\n"
                    "  Option 3 (vault):  inject it at runtime via your secrets manager\n"
                    "  Never hardcode the key in source code."
                )
            if not key.startswith("sk-ant-"):
                raise EnvironmentError(
                    "ANTHROPIC_API_KEY does not look valid (expected sk-ant-…).\n"
                    "Get a fresh key from https://console.anthropic.com/api-keys"
                )
            self._backend = sdk.Anthropic(api_key=key)

        elif self.provider == "openai":
            try:
                import openai as sdk
            except ImportError:
                raise EnvironmentError("openai package not installed. Run: pip install openai")
            # Same environment-only rule applies for OpenAI keys.
            key = os.environ.get("OPENAI_API_KEY", "").strip()
            if not key:
                raise EnvironmentError(
                    "OPENAI_API_KEY is not set.\n"
                    "  Add OPENAI_API_KEY=sk-... to .env, or inject via your secrets manager.\n"
                    "  Never hardcode the key in source code."
                )
            self._backend = sdk.OpenAI(api_key=key)

    def _complete_anthropic(self, prompt: str) -> tuple[str, Any, Any]:
        import anthropic as sdk
        try:
            msg = self._backend.messages.create(
                model=self.model,
                max_tokens=4096,
                messages=[{"role": "user", "content": prompt}],
            )
        except sdk.APIConnectionError as e:
            raise _RetryableError(str(e)) from e
        except sdk.RateLimitError as e:
            raise _RateLimitError(str(e)) from e
        usage = getattr(msg, "usage", None)
        return (
            msg.content[0].text,
            getattr(usage, "input_tokens",  "?") if usage else "?",
            getattr(usage, "output_tokens", "?") if usage else "?",
        )

    def _complete_openai(self, prompt: str) -> tuple[str, Any, Any]:
        import openai as sdk
        try:
            resp = self._backend.chat.completions.create(
                model=self.model,
                max_tokens=4096,
                messages=[{"role": "user", "content": prompt}],
            )
        except sdk.APIConnectionError as e:
            raise _RetryableError(str(e)) from e
        except sdk.RateLimitError as e:
            raise _RateLimitError(str(e)) from e
        usage = getattr(resp, "usage", None)
        return (
            resp.choices[0].message.content,
            getattr(usage, "prompt_tokens",    "?") if usage else "?",
            getattr(usage, "completion_tokens", "?") if usage else "?",
        )
