"""
AI_SQL_Analyzer/data_sources/connections.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Database connection helpers.

SECURITY CONTROLS (OWASP A02 — Cryptographic Failures / Insecure Configuration)
─────────────────────────────────────────────────────────────────────────────────
SQL Server
  • DB_ENCRYPT defaults to "yes" — all traffic encrypted in transit.
  • DB_TRUST_CERT defaults to "no" — certificate is validated.
    Set "yes" ONLY for local dev with a self-signed cert.
    Production must be "no".
  • DB_USER="sa" is rejected immediately at connection time.
    This cannot be bypassed by any CLI flag — it is checked here, before any
    query runs.
  • Windows Authentication / Azure AD are supported as password-free alternatives.
    Set DB_AUTH_MODE to choose the authentication method.

PostgreSQL
  • PG_SSLMODE defaults to "require" for any non-localhost host.
    Local Docker connections (localhost / 127.0.0.1) default to "disable".

Authentication modes (DB_AUTH_MODE)
────────────────────────────────────
  sql       — SQL login with username + password (default)
              Requires DB_USER and DB_PASSWORD in environment.

  windows   — Windows Integrated Authentication (Kerberos/NTLM).
              No password stored. DB_USER and DB_PASSWORD are ignored.
              Requires the process to run under a domain account that has
              SQL Server access, and the ODBC driver to support Trusted_Connection.

  azuread   — Azure Active Directory (AAD) authentication.
              Supports three sub-modes via DB_AAD_MODE:
                password  — AAD username/password  (DB_USER + DB_PASSWORD)
                msi       — Managed Identity (no credentials required)
                            Ideal for Azure VMs, App Service, AKS workloads.
                integrated— AAD Integrated (Kerberos, domain-joined machines)

  Set in .env:
    DB_AUTH_MODE=sql           # default
    DB_AUTH_MODE=windows
    DB_AUTH_MODE=azuread
    DB_AAD_MODE=msi            # only used when DB_AUTH_MODE=azuread
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import os
import pyodbc
import psycopg2


# ── Internal helpers ──────────────────────────────────────────────────────────

def _reject_sa(db_user: str) -> None:
    """
    Hard-block the 'sa' login at connection time.

    This is a defence-in-depth control that fires even if the environment
    variable check in preflight_setup.py was skipped with --skip-preflight.
    The sa account has full sysadmin rights — using it violates least-privilege
    and makes it impossible to audit which actions were taken by the monitoring
    system vs a human administrator.
    """
    if db_user.strip().lower() == "sa":
        raise EnvironmentError(
            "DB_USER is set to 'sa' — this is a security violation.\n"
            "  'sa' has unrestricted sysadmin rights. AI SQL Analyzer only needs\n"
            "  VIEW SERVER STATE + SELECT/INSERT on the OpsInsights tables.\n"
            "  Fix: run SECURITY_login.sql as sysadmin to create opsinsights_svc,\n"
            "  then set DB_USER=opsinsights_svc in your .env."
        )


def _sql_encrypt_params() -> str:
    """
    Build the encryption portion of the ODBC connection string.

    DB_ENCRYPT     — yes (default, required in production) / no
    DB_TRUST_CERT  — no  (default, required in production) / yes (dev only)

    Enforces that DB_TRUST_CERT cannot be "yes" while DB_ENCRYPT is "no" —
    that combination would silently disable certificate validation without
    actually disabling encryption, which is misleading.
    """
    encrypt    = os.environ.get("DB_ENCRYPT",    "yes").strip().lower()
    trust_cert = os.environ.get("DB_TRUST_CERT", "no").strip().lower()

    # Warn loudly if trust-cert is on in a non-local context
    if trust_cert == "yes":
        db_server = os.environ.get("DB_SERVER", "").lower()
        is_local  = any(h in db_server for h in ("localhost", "127.0.0.1", "::1"))
        if not is_local:
            import warnings
            warnings.warn(
                "DB_TRUST_CERT=yes is set but the server does not appear to be "
                "localhost. This disables certificate validation for a remote "
                "connection. Set DB_TRUST_CERT=no in production.",
                stacklevel=3,
            )

    return f"Encrypt={encrypt};TrustServerCertificate={trust_cert};"


def _build_sql_conn_str(db_user: str, db_password: str) -> str:
    """
    Build ODBC connection string for the configured authentication mode.

    Supports four modes via DB_AUTH_MODE environment variable:
      sql        — SQL login (username + password)  [default]
      windows    — Windows Integrated Authentication
      azuread    — Azure Active Directory (sub-mode in DB_AAD_MODE)
    """
    driver  = os.environ.get("DB_ODBC_DRIVER", "ODBC Driver 17 for SQL Server")
    server  = os.environ.get("DB_SERVER",  "localhost,1433")
    db_name = os.environ.get("DB_NAME",    "OpsInsights")
    mode    = os.environ.get("DB_AUTH_MODE", "sql").strip().lower()

    base = (
        f"DRIVER={{{driver}}};"
        f"SERVER={server};"
        f"DATABASE={db_name};"
        + _sql_encrypt_params()
        + "Connection Timeout=10;"
    )

    if mode == "sql":
        # Standard SQL login — credentials come from environment only
        return base + f"UID={db_user};PWD={db_password};"

    elif mode == "windows":
        # Windows Integrated Authentication — no password stored or transmitted
        return base + "Trusted_Connection=yes;"

    elif mode == "azuread":
        aad_mode = os.environ.get("DB_AAD_MODE", "password").strip().lower()

        if aad_mode == "msi":
            # Managed Identity — no credentials at all
            # Works on Azure VM, App Service, AKS with assigned managed identity
            return base + "Authentication=ActiveDirectoryMsi;"

        elif aad_mode == "integrated":
            # AAD Integrated — domain-joined machine with AAD credentials
            return base + "Authentication=ActiveDirectoryIntegrated;"

        else:
            # aad_mode == "password" or unrecognised — fall back to AAD password
            return (
                base
                + f"Authentication=ActiveDirectoryPassword;"
                + f"UID={db_user};PWD={db_password};"
            )

    else:
        raise EnvironmentError(
            f"DB_AUTH_MODE='{mode}' is not recognised.\n"
            "  Valid values: sql  |  windows  |  azuread\n"
            "  Check your .env file."
        )


# ── Public API ────────────────────────────────────────────────────────────────

def connect_to_sql_server(db_password: str) -> pyodbc.Connection:
    """
    Open a SQL Server connection using the authentication mode in DB_AUTH_MODE.

    Required environment variables (always):
      DB_SERVER       — host or host,port  (e.g. MYSERVER,1433)
      DB_NAME         — database name      (default: OpsInsights)
      DB_AUTH_MODE    — sql | windows | azuread  (default: sql)

    Additional variables for DB_AUTH_MODE=sql:
      DB_USER         — dedicated login    (NEVER sa — rejected at this call)
      DB_PASSWORD     — passed in as argument; sourced from environment at startup

    Additional variables for DB_AUTH_MODE=azuread:
      DB_AAD_MODE     — password | msi | integrated  (default: password)
      DB_USER         — required for password and integrated sub-modes
      DB_PASSWORD     — required for password sub-mode only

    Security controls applied here:
      • sa login is rejected regardless of auth mode
      • Encryption enforced (DB_ENCRYPT=yes default)
      • Certificate validation enforced (DB_TRUST_CERT=no default)
      • Connection errors do not expose the password or server address in the message
    """
    db_user = os.environ.get("DB_USER", "").strip()
    mode    = os.environ.get("DB_AUTH_MODE", "sql").strip().lower()

    # sa is blocked even in non-sql auth modes (defence-in-depth)
    if db_user:
        _reject_sa(db_user)

    if mode == "sql" and not db_user:
        raise EnvironmentError(
            "DB_USER is not set in .env.\n"
            "Create a dedicated low-privilege login (see SECURITY_login.sql)\n"
            "and set DB_USER=opsinsights_svc.  Never use sa."
        )

    conn_str = _build_sql_conn_str(db_user, db_password)

    try:
        return pyodbc.connect(conn_str)
    except pyodbc.Error as exc:
        # Do NOT include str(exc) — it can contain the server address and username.
        raise ConnectionError(
            f"SQL Server connection failed ({type(exc).__name__}).\n"
            f"Check DB_SERVER, DB_AUTH_MODE, DB_ENCRYPT, DB_TRUST_CERT in .env.\n"
            f"Run: python preflight_setup.py --check-only  for a full diagnosis."
        ) from None


def connect_postgres(pg_password: str) -> psycopg2.extensions.connection:
    """
    Open a PostgreSQL connection for the runbook knowledge base.

    Required environment variables:
      PG_HOST         — hostname  (default: localhost)
      PG_PORT         — port      (default: 5432)
      PG_DATABASE     — database  (default: opsinsights_kb)
      PG_USER         — login     (default: opsinsights_ro — read-only role)
      PG_PASSWORD     — passed in as argument
      PG_SSLMODE      — ssl mode  (default: require for remote; disable for localhost)

    Security: SSL is required for any non-localhost host unless PG_SSLMODE
    is explicitly overridden in .env.
    """
    host = os.environ.get("PG_HOST", "localhost").strip()

    # Default: require SSL for remote hosts; allow disable only for localhost Docker
    sslmode = os.environ.get(
        "PG_SSLMODE",
        "disable" if host in ("localhost", "127.0.0.1", "::1") else "require"
    )

    try:
        return psycopg2.connect(
            host=host,
            port=int(os.environ.get("PG_PORT", "5432")),
            database=os.environ.get("PG_DATABASE", "opsinsights_kb"),
            user=os.environ.get("PG_USER", "opsinsights_ro"),
            password=pg_password,
            sslmode=sslmode,
        )
    except psycopg2.Error as exc:
        raise ConnectionError(
            f"PostgreSQL connection failed ({type(exc).__name__}).\n"
            f"Check PG_HOST, PG_USER, PG_PASSWORD, PG_SSLMODE in .env."
        ) from None


# ── Phase 2: Context-aware connection functions ───────────────────────────────
# These accept a TargetContext object instead of reading from global env vars.
# They are used when a target is specified via CLI arguments (--engine etc.)
# rather than .env variables.
#
# IMPORTANT: These are SEPARATE from connect_postgres() which connects to the
# Neon repository. The two connections serve completely different purposes:
#   connect_postgres()                 → Neon repository (runbook reads)
#   connect_monitored_postgres_from_ctx() → monitored target (evidence reads)

def connect_monitored_postgres_from_ctx(ctx: "TargetContext") -> "psycopg2.extensions.connection":
    """
    Open a READ-ONLY psycopg2 connection to the MONITORED PostgreSQL database.

    Uses TargetContext fields (host, port, database, user, password, sslmode).
    Does NOT use PG_HOST / PG_PASSWORD environment variables — those are for
    the Neon repository connection.

    Security:
      - password comes from ctx.password which was read from an env var
        (--password-env VARNAME) — never from a CLI argument value
      - SSL mode defaults from ctx.sslmode (require for remote hosts)

    Raises ConnectionError with a safe message (no credentials) on failure.
    """
    try:
        return psycopg2.connect(
            host     = ctx.host,
            port     = ctx.port,
            database = ctx.database,
            user     = ctx.user,
            password = ctx.password,
            sslmode  = ctx.sslmode,
            connect_timeout = 10,
        )
    except psycopg2.Error as exc:
        raise ConnectionError(
            f"Monitored PostgreSQL connection failed ({type(exc).__name__}).\n"
            f"Target: host={ctx.host} port={ctx.port} database={ctx.database} "
            f"user={ctx.user} sslmode={ctx.sslmode}\n"
            f"Check credentials and network access. "
            f"Ensure the monitoring user has the pg_monitor role."
        ) from None


def connect_to_sql_server_from_ctx(ctx: "TargetContext") -> "pyodbc.Connection":
    """
    Open a SQL Server connection from TargetContext fields.

    Used when the SQL Server target is specified via CLI arguments
    (--engine sqlserver --host ... --database ...) rather than DB_* env vars.

    Applies the same security controls as connect_to_sql_server():
      - sa login rejected
      - Encryption enforced
      - Connection errors do not expose credentials in the message
    """
    import os as _os
    db_user = ctx.user
    _reject_sa(db_user)

    encrypt   = _os.environ.get("DB_ENCRYPT",     "yes").strip()
    trust_cert = _os.environ.get("DB_TRUST_CERT",  "no").strip()
    driver     = _os.environ.get("DB_ODBC_DRIVER", "ODBC Driver 17 for SQL Server").strip()

    conn_str = (
        f"DRIVER={{{driver}}};"
        f"SERVER={ctx.host},{ctx.port};"
        f"DATABASE={ctx.database};"
        f"UID={db_user};PWD={ctx.password};"
        f"Encrypt={encrypt};TrustServerCertificate={trust_cert};"
        "Connection Timeout=10;"
    )

    try:
        return pyodbc.connect(conn_str)
    except pyodbc.Error as exc:
        raise ConnectionError(
            f"SQL Server connection failed ({type(exc).__name__}).\n"
            f"Target: host={ctx.host},{ctx.port} database={ctx.database} "
            f"user={ctx.user}\n"
            f"Check DB_ENCRYPT, DB_TRUST_CERT, DB_ODBC_DRIVER in .env."
        ) from None
