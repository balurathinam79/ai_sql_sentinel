"""
AI_SQL_Analyzer/config/settings.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Environment validation and runtime configuration.

SECRET SOURCING POLICY (OWASP A02)
────────────────────────────────────
All secrets (passwords, API keys) are read exclusively from the process
environment.  python-dotenv loads .env into os.environ at startup — the
values never touch Python code as literals.

Accepted secret sources (in priority order, as dotenv resolves them):
  1. Shell environment variables  — highest priority, always wins over .env
  2. .env file in the project root — git-ignored, local deployment only
  3. Secrets manager injection    — set variables before the process starts
     (e.g. Azure Key Vault ref, AWS Secrets Manager, HashiCorp Vault agent)

What is NEVER acceptable:
  • A default= value that contains a real credential in _require_env()
  • A hardcoded key or password anywhere in source code
  • Checking a key value into git (even in a "private" repository)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import os
from dataclasses import dataclass
from dotenv import load_dotenv

# Load .env into os.environ — has no effect if the variable is already set
# in the shell (shell environment always takes precedence over .env).
load_dotenv()


def _require_env(name: str, purpose: str) -> str:
    """
    Return the value of environment variable `name`, or raise EnvironmentError.

    Uses os.environ (not os.getenv) so the caller can be certain the value
    came from the process environment, not a Python default.
    """
    val = os.environ.get(name, "").strip()
    if not val:
        raise EnvironmentError(
            f"Missing required environment variable: {name}\n"
            f"  Purpose : {purpose}\n"
            f"  Options :\n"
            f"    1. Add {name}=<value> to your .env file (git-ignored)\n"
            f"    2. Export it in your shell:  export {name}=<value>\n"
            f"    3. Inject it via your secrets manager before starting the process"
        )
    return val


@dataclass(frozen=True)
class RuntimeConfig:
    db_server:      str
    db_name:        str
    db_user:        str
    db_password:    str
    db_encrypt:     str
    db_trust_cert:  str
    db_odbc_driver: str
    db_auth_mode:   str       # sql | windows | azuread
    db_aad_mode:    str       # password | msi | integrated (only for azuread)

    pg_host:        str
    pg_port:        int
    pg_database:    str
    pg_user:        str
    pg_password:    str
    pg_sslmode:     str

    anthropic_api_key: str | None
    anthropic_model:   str

    incident_lookback_days:      int
    incident_memory_top_n:       int
    temporal_correlation_minutes: int


def load_runtime_config() -> RuntimeConfig:
    """
    Build RuntimeConfig from environment variables.

    Passwords are read here and passed around as function arguments — they are
    never stored in module-level globals where they could be accidentally logged.
    """
    auth_mode = os.environ.get("DB_AUTH_MODE", "sql").strip().lower()

    # For Windows/Azure-AD modes, DB_USER and DB_PASSWORD are optional
    # (MSI and Windows auth require neither).
    if auth_mode == "sql":
        db_user     = _require_env("DB_USER",     "SQL Server login (not sa)")
        db_password = _require_env("DB_PASSWORD", "SQL Server password")
    elif auth_mode in ("windows", "azuread"):
        db_user     = os.environ.get("DB_USER",     "").strip()
        db_password = os.environ.get("DB_PASSWORD", "").strip()
        # MSI requires neither; password sub-mode requires both
        aad_sub = os.environ.get("DB_AAD_MODE", "password").strip().lower()
        if auth_mode == "azuread" and aad_sub == "password":
            if not db_user or not db_password:
                raise EnvironmentError(
                    "DB_AUTH_MODE=azuread with DB_AAD_MODE=password requires "
                    "DB_USER and DB_PASSWORD in the environment.\n"
                    "For a password-free option, set DB_AAD_MODE=msi."
                )
    else:
        raise EnvironmentError(
            f"DB_AUTH_MODE='{auth_mode}' is not recognised. "
            "Valid values: sql | windows | azuread"
        )

    return RuntimeConfig(
        db_server      = _require_env("DB_SERVER", "SQL Server host or host,port"),
        db_name        = os.environ.get("DB_NAME",        "OpsInsights").strip(),
        db_user        = db_user,
        db_password    = db_password,
        db_encrypt     = os.environ.get("DB_ENCRYPT",     "yes").strip(),
        db_trust_cert  = os.environ.get("DB_TRUST_CERT",  "no").strip(),
        db_odbc_driver = os.environ.get("DB_ODBC_DRIVER", "ODBC Driver 17 for SQL Server").strip(),
        db_auth_mode   = auth_mode,
        db_aad_mode    = os.environ.get("DB_AAD_MODE",    "password").strip().lower(),

        pg_host        = os.environ.get("PG_HOST",        "localhost").strip(),
        pg_port        = int(os.environ.get("PG_PORT",    "5432")),
        pg_database    = os.environ.get("PG_DATABASE",    "opsinsights_kb").strip(),
        pg_user        = os.environ.get("PG_USER",        "opsinsights_ro").strip(),
        pg_password    = os.environ.get("PG_PASSWORD",    "").strip(),
        pg_sslmode     = os.environ.get("PG_SSLMODE",     "").strip(),

        anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY"),
        anthropic_model   = os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-20250514").strip(),

        incident_lookback_days       = int(os.environ.get("INCIDENT_LOOKBACK_DAYS",      "7")),
        incident_memory_top_n        = int(os.environ.get("INCIDENT_MEMORY_TOP_N",       "5")),
        temporal_correlation_minutes = int(os.environ.get("TEMPORAL_CORRELATION_MINUTES","15")),
    )
