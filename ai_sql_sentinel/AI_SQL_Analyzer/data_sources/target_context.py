"""
AI_SQL_Analyzer/data_sources/target_context.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TargetContext — the single source of truth for which database is being monitored.

WHY THIS EXISTS
───────────────
Previously, every function that needed to know which database was being
monitored called ensure_target_registered() independently. That function
reads DB_SERVER and DB_NAME from environment variables and caches the result
in a module-level global (_CACHED_TARGET_ID). This works when there is only
one target per process, but breaks silently when a PostgreSQL target is
introduced: all 14 call sites return the SQL Server target_id (from the
cache) regardless of which engine is actually being monitored.

TargetContext fixes this by:
  1. Building the full target identity ONCE in main() from CLI args or .env
  2. Storing target_id in the context after registration
  3. Passing the context explicitly to every function that needs it

No function below main() ever calls ensure_target_registered() directly.

PASSWORD SECURITY
─────────────────
Passwords are NEVER accepted as CLI argument values. --password-env VARNAME
is the only accepted form. Python reads os.getenv(VARNAME) internally.
This prevents passwords from appearing in 'ps aux' output, where they would
be visible to any user on the system.

LABEL VALIDATION
────────────────
Labels are sanitized to prevent XSS if rendered in a web dashboard and
injection if passed to other systems. Allowed: A-Z a-z 0-9 space - _ .
Max 100 characters.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Optional

# ── Label validation ──────────────────────────────────────────────────────────
# Allowed: alphanumeric + space, hyphen, underscore, dot. Max 100 chars.
# Rejects: HTML tags, quotes, semicolons, path separators — anything that
# could cause XSS if the label is rendered in a dashboard.
_LABEL_PATTERN = re.compile(r'^[A-Za-z0-9 _.\-]{1,100}$')


def _validate_label(label: str) -> None:
    """
    Raise ValueError if the label contains characters that could cause
    XSS or injection when stored and later displayed.

    Called from _build_target_context() before any database registration.
    """
    if not label or not label.strip():
        raise ValueError(
            "--label is required when --engine is specified.\n"
            "Example: --label \"ClientA Production\""
        )
    if not _LABEL_PATTERN.match(label):
        raise ValueError(
            f"Invalid --label value: {repr(label)}\n"
            "Allowed characters: A-Z  a-z  0-9  space  -  _  .\n"
            "Maximum length: 100 characters.\n"
            "Rejected characters: < > \" ' ; / \\ and all control characters."
        )


# ── TargetContext dataclass ───────────────────────────────────────────────────

@dataclass
class TargetContext:
    """
    Complete identity and credentials for one monitored database target.

    Built ONCE in main() from parsed CLI arguments or .env variables.
    Passed explicitly to every function that needs database identity.
    Never derived from module-level globals after initial construction.

    Fields
    ──────
    engine   : 'sqlserver' | 'postgresql'
    host     : hostname only — port is stored separately
    port     : numeric port (1433 for SQL Server, 5432 for PostgreSQL default)
    database : database name on the target server
    user     : login name / PostgreSQL role
    password : credential — read from environment variable, never CLI value
    label    : validated human-readable name stored in monitored_targets
    sslmode  : PostgreSQL SSL mode (ignored for SQL Server)
    utc_offset: hours offset between monitored server local time and UTC
                Used to align historical replay timestamps. Default 0 (UTC).

    target_id: set by ensure_target_registered_from_ctx() after registration.
               None until registration runs.

    Capability flags (loaded from monitored_targets after registration):
      supports_agent_jobs       False for PostgreSQL (no SQL Agent)
      supports_cdc              False for PostgreSQL (no CDC)
      supports_deadlock_capture True for both engines
      supports_replication      True for PostgreSQL, False for SQL Server
    """
    engine:        str
    host:          str
    port:          int
    database:      str
    user:          str
    password:      str           # read from env var — NEVER a CLI literal value
    label:         str
    sslmode:       str = "require"
    utc_offset:    float = 0.0

    # Set after ensure_target_registered_from_ctx(ctx) is called
    target_id: Optional[int] = field(default=None, repr=False)

    # Capability flags — defaults match SQL Server behaviour (backward-compat)
    supports_agent_jobs:       bool = True
    supports_cdc:              bool = False
    supports_deadlock_capture: bool = True
    supports_replication:      bool = False

    def __post_init__(self):
        """Validate engine value on construction."""
        if self.engine not in ("sqlserver", "postgresql"):
            raise ValueError(
                f"Invalid engine: {repr(self.engine)}. "
                "Valid values: 'sqlserver' | 'postgresql'"
            )


# ── Context builders ──────────────────────────────────────────────────────────

def _build_target_context(args) -> TargetContext:
    """
    Build a TargetContext from parsed argparse Namespace.

    Two paths:
      1. CLI target specified (args.engine is set):
           Reads password from the named environment variable (--password-env).
           Validates label. Derives port default from engine.

      2. Fallback to .env (args.engine is None or absent):
           Reads DB_* variables — existing SQL Server behaviour unchanged.
           Returns a TargetContext with engine='sqlserver'.

    Raises EnvironmentError if the password env var is not set or empty.
    Raises ValueError if the label fails validation.
    """
    engine = getattr(args, "engine", None)

    if engine:
        engine = engine.lower()

        # Validate label before anything else
        label = getattr(args, "label", None) or ""
        _validate_label(label)

        # --password-env VARNAME: read password from environment variable.
        # The variable NAME appears in 'ps aux', never the password value.
        pw_var = getattr(args, "password_env", None)
        if not pw_var:
            raise EnvironmentError(
                "--password-env is required when --engine is specified.\n"
                "Provide the name of an environment variable holding the password.\n"
                "Example: --password-env CLIENTD_PG_PASSWORD\n"
                "Then: export CLIENTD_PG_PASSWORD=<your-password>"
            )
        password = os.getenv(pw_var, "").strip()
        if not password:
            raise EnvironmentError(
                f"Environment variable '{pw_var}' is not set or is empty.\n"
                f"Set it before running:\n"
                f"  Windows: $env:{pw_var} = '<password>'\n"
                f"  Linux:   export {pw_var}=<password>"
            )

        # Parse host — strip embedded port if user accidentally included it
        raw_host = (getattr(args, "host", None) or "").strip()
        host = raw_host.split(",")[0].split(":")[0].strip()
        if not host:
            raise ValueError("--host is required when --engine is specified.")

        # Port defaults
        default_port = 5432 if engine == "postgresql" else 1433
        port = int(getattr(args, "port", None) or default_port)

        database = (getattr(args, "database", None) or "").strip()
        if not database:
            raise ValueError("--database is required when --engine is specified.")

        user = (getattr(args, "user", None) or "").strip()
        if not user:
            raise ValueError("--user is required when --engine is specified.")

        sslmode = (getattr(args, "sslmode", None) or "").strip()
        if not sslmode:
            # Default: require for remote, disable for localhost
            sslmode = "disable" if host in ("localhost", "127.0.0.1", "::1") else "require"

        utc_offset = float(getattr(args, "utc_offset", None) or 0.0)

        ctx = TargetContext(
            engine=engine,
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            label=label,
            sslmode=sslmode,
            utc_offset=utc_offset,
        )

        # Set capability flags based on engine
        if engine == "postgresql":
            ctx.supports_agent_jobs = False
            ctx.supports_cdc        = False
            ctx.supports_replication = True

        return ctx

    else:
        # No --engine flag — fall back to .env (existing behaviour)
        return _build_context_from_env()


def _build_context_from_env() -> TargetContext:
    """
    Build a TargetContext from DB_* environment variables.
    This is the existing SQL Server behaviour — zero breaking change
    for deployments that do not use --engine.
    """
    db_server = os.getenv("DB_SERVER", "localhost,1433").strip()
    host = db_server.split(",")[0].strip()
    try:
        port = int(db_server.split(",")[1].strip())
    except (IndexError, ValueError):
        port = 1433

    return TargetContext(
        engine   = "sqlserver",
        host     = host,
        port     = port,
        database = os.getenv("DB_NAME", "OpsInsights").strip(),
        user     = os.getenv("DB_USER", "").strip(),
        password = os.getenv("DB_PASSWORD", "").strip(),
        label    = f"sqlserver:{host}/{os.getenv('DB_NAME','OpsInsights')}",
        sslmode  = "disable",   # not used for SQL Server
        utc_offset = float(os.getenv("DB_UTC_OFFSET_HOURS", "0")),
        supports_agent_jobs       = True,
        supports_cdc              = False,  # checked at runtime
        supports_deadlock_capture = True,
        supports_replication      = False,
    )
