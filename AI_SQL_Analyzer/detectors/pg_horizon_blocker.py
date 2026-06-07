"""
AI_SQL_Analyzer/detectors/pg_horizon_blocker.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Detector 15 (PostgreSQL): Visibility Horizon Blocker

WHAT THIS DETECTOR CATCHES
---------------------------
Three distinct objects that pin the PostgreSQL visibility horizon — the global
cleanup boundary that autovacuum must advance to prevent wraparound. When any
of these objects exists, autovacuum cannot freeze rows regardless of how well
it is tuned, making D13's XID wraparound risk inevitable rather than avoidable.

This is the root-cause complement to D13. D13 says "XID age is rising."
D15 says "here is why autovacuum cannot resolve it."

WHY ALL THREE SIGNALS BELONG IN ONE DETECTOR
---------------------------------------------
Stale replication slots (Signal A), forgotten prepared transactions (Signal B),
and MultiXact exhaustion (Signal C) are three different ways to hold the same
internal system — the PostgreSQL visibility horizon — hostage. Senior engineers
(Laurenz Albe, Robert Haas, Jeremy Schneider) consistently describe these as
"maintenance blockers disguised as maintenance problems": autovacuum looks busy
but can never catch up because a separate object is holding the global xmin.

All three:
  - Block the cleanup horizon (different mechanism, identical outcome)
  - Make D13's XID wraparound risk irreversible without targeted intervention
  - Are invisible to query-level monitoring (no slow query, no lock chain)
  - Are fixed with specific SQL commands, not tuning

SIGNALS
-------
Signal A — Stale replication slot pinning xmin or catalog_xmin
  Fires when a replication slot has xmin_age > SLOT_XMIN_WARN_THRESHOLD OR
  catalog_xmin_age > SLOT_CATALOG_XMIN_WARN_THRESHOLD.
  - xmin prevents dead tuple cleanup across ALL tables (table bloat and
    disk growth proportional to write rate since slot went stale)
  - catalog_xmin can prevent cleanup of old catalog tuples and hold a very
    old global horizon, which can indirectly worsen vacuum/freeze pressure
    across the cluster — particularly for tables that depend on catalog
    rows being cleaned up before their own freeze can proceed
  - Active-but-slow slots with no old catalog_xmin are suppressed (see below)

Signal B — Forgotten prepared transaction holding old xid
  Fires when any row in pg_prepared_xacts has xid_age > PREP_XID_WARN_THRESHOLD
  OR has been waiting > PREP_AGE_HOURS_WARN hours.
  - The originating session is gone; the prepared xact persists silently
  - Its xid pins the global horizon even though no connection holds it
  - Robert Haas on pgsql-hackers: "Commit or roll back old prepared
    transactions" is the first step before any anti-wraparound action
  - If max_prepared_transactions = 0 (default), this signal never fires
    (correct — no prepared xacts can exist)

Signal C — MultiXact ID (MXID) exhaustion risk
  Fires when any table has mxid_age(relminmxid) > MXID_WARN_THRESHOLD.
  - MultiXacts are used when multiple transactions lock the same row
    (common in FK-heavy and row-lock-heavy workloads)
  - MXID has the same 2.1B wraparound limit as XID — when exhausted,
    PostgreSQL can produce write failures or trigger emergency anti-wraparound
    behaviour; exact error messages vary by condition and PostgreSQL version
  - D13 tracks age(relfrozenxid) but NOT mxid_age(relminmxid): this is
    a genuine blind spot in most PostgreSQL monitoring tools

ADAPTIVE THRESHOLDS
-------------------
Static XIDs-until-threshold comparisons are fragile because each cluster
may have autovacuum_freeze_max_age tuned differently. D15 reads the actual
configured freeze age from pg_settings and computes thresholds as multiples
of the configured ceiling, so clusters with aggressive autovacuum get earlier
warnings and clusters with deliberately high limits avoid false positives.

  autovacuum_freeze_max_age  (default 200M) → slot/prep warn at 0.25–0.50×
  autovacuum_multixact_freeze_max_age (default 400M) → MXID warn at 0.50×, crit at 0.75×

Thresholds are computed directly as fractions of the configured ceiling with
no static-floor override. A cluster with freeze_max_age=200M warns at 100M
xmin_age. A cluster deliberately tuned to 500M warns at 250M — later in
absolute terms but still at the same relative risk fraction.
If pg_settings cannot be read, _read_freeze_ages() falls back to PostgreSQL
defaults (200M, 400M), so arithmetic always produces valid thresholds.

CORRELATION WITH D13
--------------------
detect_pg_horizon_blocker_pattern() accepts the D13 DataFrame (vac_df) as
an optional argument. If D13 is also firing (wraparound risk present), the
returned severity is escalated to CRITICAL. If D15 fires alone (D13 not yet
triggered), the severity is WARNING — an early warning before D13 wakes up.
This implements the reviewer's "if D13 high AND D15 → critical" logic at the
detector level rather than at the orchestration level.

SUPPRESSION (NOISE CONTROL)
----------------------------
Signal A suppression is applied per-row in the SQL WHERE clause:
  A slot is suppressed only when active = TRUE AND catalog_xmin IS NULL
  AND retained_wal_bytes < SLOT_WAL_ACTIVE_SUPPRESS_BYTES.
  This means an active slot that is keeping up (small WAL backlog, no
  catalog_xmin) is not surfaced. Critically, an active slot with an old
  catalog_xmin is NEVER suppressed — that is the case D7 cannot see and
  D15 must catch. NULL xmin is normal for physical slots and for logical
  slots before they decode their first row; the WHERE clause only fires
  when xmin or catalog_xmin is NOT NULL and age-exceeds the threshold.

WHAT IT DOES NOT DUPLICATE
---------------------------
  D7 (wal_replication): fires on replay lag bytes and inactive slot WAL
    retention. D15 Signal A adds the xmin/catalog_xmin horizon dimension
    that D7 cannot see — a slot can have small WAL retention but still
    pin a very old xmin if the consumer is slow rather than absent.
  D13 (pg_vacuum_lag): fires on XID age rising (relfrozenxid). D15 fires
    on why XID age cannot be resolved — the upstream blocker D13 cannot
    diagnose on its own.

AVAILABILITY / PERMISSIONS
---------------------------
  pg_replication_slots — requires pg_monitor (already held)
  pg_prepared_xacts    — requires pg_monitor (already held)
  pg_class.relminmxid  — public catalog, no extra grant needed
  pg_settings          — requires pg_monitor (already held)

THRESHOLDS (static fallbacks — overridden by adaptive calculation)
-------------------------------------------------------------------
  SLOT_XMIN_WARN_THRESHOLD         = 1_000_000   xmin age before warning
  SLOT_CATALOG_XMIN_WARN_THRESHOLD =   500_000   catalog_xmin age (tighter)
  SLOT_WAL_ACTIVE_SUPPRESS_BYTES   = 524_288_000  512MB — active slot ignored below
  PREP_XID_WARN_THRESHOLD          =   500_000   prepared xact xid age
  PREP_AGE_HOURS_WARN              =         1   prepared xact time age (hours)
  MXID_WARN_THRESHOLD              = 500_000_000  mxid_age warn
  MXID_CRIT_THRESHOLD              = 1_500_000_000 mxid_age critical
"""

from __future__ import annotations

import pandas as pd

# ── Static fallback thresholds (overridden by adaptive calculation) ───────────
SLOT_XMIN_WARN_THRESHOLD          = 1_000_000     # xmin_age before warning
SLOT_CATALOG_XMIN_WARN_THRESHOLD  =   500_000     # catalog_xmin_age — tighter
SLOT_WAL_ACTIVE_SUPPRESS_BYTES    = 524_288_000   # 512MB — suppress active+healthy slots
PREP_XID_WARN_THRESHOLD           =   500_000     # prepared xact xid_age
PREP_AGE_HOURS_WARN               =         1     # prepared xact hours waiting
MXID_WARN_THRESHOLD               = 500_000_000   # mxid_age warn
MXID_CRIT_THRESHOLD               = 1_500_000_000 # mxid_age critical


def _read_freeze_ages(conn) -> tuple[int, int]:
    """
    Read autovacuum_freeze_max_age and autovacuum_multixact_freeze_max_age
    from pg_settings. Returns (freeze_max_age, multixact_freeze_max_age).
    Falls back to PostgreSQL defaults (200M, 400M) if pg_settings is unreadable.
    """
    try:
        cfg = pd.read_sql("""
            SELECT name, setting
            FROM pg_settings
            WHERE name IN (
                'autovacuum_freeze_max_age',
                'autovacuum_multixact_freeze_max_age'
            );
        """, conn)
        freeze_age = int(
            cfg.loc[cfg["name"] == "autovacuum_freeze_max_age", "setting"]
            .iloc[0]
        ) if len(cfg) > 0 else 200_000_000
        mxid_age = int(
            cfg.loc[cfg["name"] == "autovacuum_multixact_freeze_max_age", "setting"]
            .iloc[0]
        ) if len(cfg) > 0 else 400_000_000
        return freeze_age, mxid_age
    except Exception:
        return 200_000_000, 400_000_000


def get_pg_horizon_blocker_evidence(ctx) -> dict[str, pd.DataFrame]:
    """
    Returns dict with keys:
        "stale_slots"       — Signal A: slots with old xmin or catalog_xmin
        "prepared_xacts"    — Signal B: forgotten prepared transactions
        "mxid_risk_tables"  — Signal C: tables with high mxid_age(relminmxid)
        "settings"          — autovacuum freeze age settings (for context)

    Never raises. Each key is an empty DataFrame on failure.

    Adaptive thresholds are computed from autovacuum_freeze_max_age and
    autovacuum_multixact_freeze_max_age read from pg_settings at query time.
    Active slots with small WAL retention are suppressed (noise control).
    """
    from AI_SQL_Analyzer.data_sources.connections import (
        connect_monitored_postgres_from_ctx,
    )

    empty: dict[str, pd.DataFrame] = {
        "stale_slots":      pd.DataFrame(),
        "prepared_xacts":   pd.DataFrame(),
        "mxid_risk_tables": pd.DataFrame(),
        "settings":         pd.DataFrame(),
    }

    try:
        conn = connect_monitored_postgres_from_ctx(ctx)
    except Exception as e:
        print(f"  ⚠️  D15 horizon_blocker: connection failed ({e})")
        return empty

    result = dict(empty)

    # Read adaptive thresholds
    freeze_max_age, mxid_freeze_max_age = _read_freeze_ages(conn)

    # Adaptive thresholds computed directly from configured freeze ages.
    # No max() against static defaults — that would defeat adaptive intent:
    # a cluster with freeze_max_age=200M must warn at 100M (not the static 1M floor).
    # If pg_settings is unreadable, _read_freeze_ages() returns PostgreSQL defaults
    # (200M, 400M) so the arithmetic still produces meaningful thresholds.
    slot_xmin_warn         = int(freeze_max_age * 0.50)
    slot_catalog_xmin_warn = int(freeze_max_age * 0.25)   # tighter — catalog vacuum is critical
    prep_xid_warn          = int(freeze_max_age * 0.25)
    mxid_warn              = int(mxid_freeze_max_age * 0.50)
    mxid_crit              = int(mxid_freeze_max_age * 0.75)

    # Store settings for context in description and AI prompt
    result["settings"] = pd.DataFrame([{
        "autovacuum_freeze_max_age":           freeze_max_age,
        "autovacuum_multixact_freeze_max_age":  mxid_freeze_max_age,
        "adaptive_slot_xmin_warn":             slot_xmin_warn,
        "adaptive_slot_catalog_xmin_warn":     slot_catalog_xmin_warn,
        "adaptive_prep_xid_warn":              prep_xid_warn,
        "adaptive_mxid_warn":                  mxid_warn,
        "adaptive_mxid_crit":                  mxid_crit,
    }])

    # ── Signal A: Stale replication slots pinning xmin/catalog_xmin ──────────
    # inactive_since was added in PostgreSQL 14. Neon poolers and some other
    # connection proxies may not expose it even on PG 14+ backends.
    # Rather than relying on server_version_num (which poolers can also mask),
    # we check information_schema.columns directly — this works on every
    # PostgreSQL version and every proxy/pooler without exception.
    try:
        _col_check = pd.read_sql("""
            SELECT 1 AS exists
            FROM information_schema.columns
            WHERE table_schema = 'pg_catalog'
              AND table_name   = 'pg_replication_slots'
              AND column_name  = 'inactive_since'
            LIMIT 1;
        """, conn)
        _has_inactive_since = len(_col_check) > 0
    except Exception:
        _has_inactive_since = False

    _inactive_cols = (
        "inactive_since,\n"
        "                EXTRACT(EPOCH FROM (NOW() - inactive_since))\n"
        "                    / 3600                                    AS inactive_hours,"
        if _has_inactive_since else
        "NULL::timestamptz                             AS inactive_since,\n"
        "                NULL::float                                   AS inactive_hours,"
    )

    try:
        result["stale_slots"] = pd.read_sql(f"""
            SELECT
                slot_name,
                slot_type,
                database,
                plugin,
                active,
                xmin,
                catalog_xmin,
                CASE WHEN xmin IS NOT NULL
                     THEN age(xmin) ELSE NULL END             AS xmin_age,
                CASE WHEN catalog_xmin IS NOT NULL
                     THEN age(catalog_xmin) ELSE NULL END     AS catalog_xmin_age,
                {_inactive_cols}
                pg_wal_lsn_diff(
                    pg_current_wal_lsn(), restart_lsn
                )                                             AS retained_wal_bytes,
                CASE
                    WHEN catalog_xmin IS NOT NULL
                         AND age(catalog_xmin) >= %(cat_warn)s THEN 'CRITICAL'
                    WHEN xmin IS NOT NULL
                         AND age(xmin) >= %(xmin_warn)s THEN 'WARNING'
                    WHEN catalog_xmin IS NOT NULL THEN 'WATCH'
                    ELSE 'WATCH'
                END                                           AS severity
            FROM pg_replication_slots
            WHERE
                -- Signal: old xmin or catalog_xmin
                (
                    (xmin IS NOT NULL AND age(xmin) >= %(xmin_warn)s)
                    OR
                    (catalog_xmin IS NOT NULL AND age(catalog_xmin) >= %(cat_warn)s)
                )
                -- Suppress: active slot with small WAL retention AND no old catalog_xmin.
                -- Do NOT suppress old catalog_xmin regardless of WAL retention —
                -- an active logical slot can retain little WAL but still hold an
                -- old catalog_xmin that blocks catalog vacuum (exactly what D7 misses).
                AND NOT (
                    active = TRUE
                    AND catalog_xmin IS NULL
                    AND pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)
                        < %(suppress_bytes)s
                )
            ORDER BY
                COALESCE(age(catalog_xmin), 0) DESC,
                COALESCE(age(xmin), 0) DESC;
        """, conn, params={
            "xmin_warn":      slot_xmin_warn,
            "cat_warn":       slot_catalog_xmin_warn,
            "suppress_bytes": SLOT_WAL_ACTIVE_SUPPRESS_BYTES,
        })
    except Exception as e:
        print(f"  ⚠️  D15 Signal A (stale slots) skipped ({type(e).__name__}: {e})")
        result["stale_slots"] = pd.DataFrame()
        # Roll back the aborted transaction so Signals B and C can still execute
        # on the same connection. Without this, any query on an aborted psycopg2
        # transaction raises InFailedSqlTransaction immediately.
        try:
            conn.rollback()
        except Exception:
            pass

    # ── Signal B: Forgotten prepared transactions ─────────────────────────────
    # max_prepared_transactions=0 (default) means this view is always empty —
    # the query is harmless and will return 0 rows on most installations.
    try:
        result["prepared_xacts"] = pd.read_sql("""
            SELECT
                gid,
                prepared,
                owner,
                database,
                transaction                                       AS xid,
                age(transaction)                                  AS xid_age,
                ROUND(
                    EXTRACT(EPOCH FROM (NOW() - prepared)) / 3600,
                    2
                )                                                 AS hours_old,
                CASE
                    WHEN age(transaction) >= %(xid_crit)s THEN 'CRITICAL'
                    WHEN EXTRACT(EPOCH FROM (NOW() - prepared)) / 3600
                         >= %(hours_warn)s THEN 'WARNING'
                    ELSE 'WARNING'
                END                                               AS severity
            FROM pg_prepared_xacts
            WHERE age(transaction) >= %(xid_warn)s
               OR EXTRACT(EPOCH FROM (NOW() - prepared)) / 3600 >= %(hours_warn)s
            ORDER BY age(transaction) DESC;
        """, conn, params={
            "xid_warn":   prep_xid_warn,
            "xid_crit":   int(freeze_max_age * 0.75),
            "hours_warn": PREP_AGE_HOURS_WARN,
        })
    except Exception as e:
        print(f"  ⚠️  D15 Signal B (prepared xacts) skipped ({type(e).__name__}: {e})")
        result["prepared_xacts"] = pd.DataFrame()
        try:
            conn.rollback()
        except Exception:
            pass

    # ── Signal C: MultiXact ID exhaustion risk ────────────────────────────────
    # D13 tracks age(relfrozenxid). This tracks mxid_age(relminmxid) — the
    # separate MXID horizon, commonly zero in most monitoring tools.
    try:
        result["mxid_risk_tables"] = pd.read_sql("""
            SELECT
                n.nspname                                         AS schema_name,
                c.relname                                         AS table_name,
                mxid_age(c.relminmxid)                           AS mxid_age,
                2100000000 - mxid_age(c.relminmxid)              AS mxids_until_limit,
                c.relminmxid::text                               AS relminmxid,
                ROUND(
                    pg_total_relation_size(c.oid) / (1024.0 * 1024),
                    1
                )                                                 AS table_size_mb,
                CASE
                    WHEN mxid_age(c.relminmxid) >= %(crit)s THEN 'CRITICAL'
                    ELSE 'WARNING'
                END                                               AS severity
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'm', 't')
              AND mxid_age(c.relminmxid) >= %(warn)s
            ORDER BY mxid_age(c.relminmxid) DESC
            LIMIT 10;
        """, conn, params={
            "warn": mxid_warn,
            "crit": mxid_crit,
        })
    except Exception as e:
        print(f"  ⚠️  D15 Signal C (MXID exhaustion) skipped ({type(e).__name__}: {e})")
        result["mxid_risk_tables"] = pd.DataFrame()
        try:
            conn.rollback()
        except Exception:
            pass

    try:
        conn.close()
    except Exception:
        pass

    return result


def detect_pg_horizon_blocker_pattern(
    evidence: dict[str, pd.DataFrame],
    vac_df: pd.DataFrame | None = None,
) -> bool:
    """
    Returns True if any signal fires.

    vac_df is the D13 DataFrame (optional). When D13 has WRAPAROUND rows,
    severity escalates to CRITICAL in build_pg_horizon_blocker_description()
    — but the detection bool is True regardless of D13 state.
    """
    if evidence is None:
        return False

    stale_slots    = evidence.get("stale_slots",      pd.DataFrame())
    prepared_xacts = evidence.get("prepared_xacts",   pd.DataFrame())
    mxid_tables    = evidence.get("mxid_risk_tables", pd.DataFrame())

    return (
        (stale_slots is not None    and len(stale_slots) > 0)
        or (prepared_xacts is not None  and len(prepared_xacts) > 0)
        or (mxid_tables is not None     and len(mxid_tables) > 0)
    )


def build_pg_horizon_blocker_description(
    evidence: dict[str, pd.DataFrame],
    vac_df: pd.DataFrame | None = None,
) -> str:
    """
    Build human-readable description for register_issue() and the AI prompt.

    vac_df: D13 DataFrame — when WRAPAROUND rows are present, the description
    escalates severity and explicitly links D15 to D13's active risk.
    """
    if evidence is None:
        return "PostgreSQL visibility horizon blocker: no significant findings."

    stale_slots    = evidence.get("stale_slots",      pd.DataFrame())
    prepared_xacts = evidence.get("prepared_xacts",   pd.DataFrame())
    mxid_tables    = evidence.get("mxid_risk_tables", pd.DataFrame())
    settings       = evidence.get("settings",         pd.DataFrame())

    # D13 correlation check
    d13_active = False
    if vac_df is not None and len(vac_df) > 0:
        d13_active = "WRAPAROUND" in vac_df.get("signal_type", pd.Series()).values

    freeze_max_age = (
        int(settings.iloc[0].get("autovacuum_freeze_max_age", 200_000_000))
        if len(settings) > 0 else 200_000_000
    )

    parts = []

    # Signal A
    if stale_slots is not None and len(stale_slots) > 0:
        top = stale_slots.iloc[0]
        cat_age  = top.get("catalog_xmin_age")
        xmin_age = top.get("xmin_age")
        wal_bytes = top.get("retained_wal_bytes", 0) or 0
        active   = top.get("active", False)
        sev      = top.get("severity", "WARNING")

        cat_str  = f"catalog_xmin_age={int(cat_age):,}" if cat_age is not None else ""
        xmin_str = f"xmin_age={int(xmin_age):,}" if xmin_age is not None else ""
        age_str  = " | ".join(filter(None, [cat_str, xmin_str]))

        parts.append(
            f"Signal A — Stale replication slot xmin pinning [{sev}]: "
            f"{len(stale_slots)} slot(s) holding old cleanup horizon. "
            f"Top offender: slot='{top.get('slot_name', '?')}' "
            f"type={top.get('slot_type', '?')} active={active} "
            f"{age_str} retained_wal={wal_bytes / 1_048_576:.0f}MB. "
            f"{'catalog_xmin may be preventing cleanup of old catalog tuples, worsening freeze pressure cluster-wide.' if cat_age is not None else 'xmin is preventing dead tuple cleanup across user tables.'} "
            f"autovacuum_freeze_max_age={freeze_max_age:,}. "
            f"Candidate action after confirming consumer is gone: "
            f"SELECT pg_drop_replication_slot('{top.get('slot_name', '<slot>')}'); "
            f"— validate consumer state before executing."
        )

    # Signal B
    if prepared_xacts is not None and len(prepared_xacts) > 0:
        top = prepared_xacts.iloc[0]
        sev = top.get("severity", "WARNING")
        parts.append(
            f"Signal B — Forgotten prepared transaction [{sev}]: "
            f"{len(prepared_xacts)} prepared xact(s) holding old xid. "
            f"Top: gid='{top.get('gid', '?')}' db='{top.get('database', '?')}' "
            f"owner='{top.get('owner', '?')}' "
            f"xid_age={int(top.get('xid_age', 0)):,} "
            f"hours_waiting={top.get('hours_old', 0):.1f}h. "
            f"The originating session is gone — this xid pins the global horizon silently. "
            f"Candidate action after confirming intent with the XA transaction manager: "
            f"COMMIT PREPARED '{top.get('gid', '<gid>')}' or "
            f"ROLLBACK PREPARED '{top.get('gid', '<gid>')}' (outside a transaction block). "
            f"Do not resolve without confirming intent — incorrect resolution can cause data loss. "
            f"If 2PC is unused, set max_prepared_transactions=0 to prevent recurrence."
        )

    # Signal C
    if mxid_tables is not None and len(mxid_tables) > 0:
        top      = mxid_tables.iloc[0]
        sev      = top.get("severity", "WARNING")
        mxid_age = int(top.get("mxid_age", 0))
        mxids_left = int(top.get("mxids_until_limit", 0))
        parts.append(
            f"Signal C — MultiXact ID (MXID) exhaustion risk [{sev}]: "
            f"{len(mxid_tables)} table(s) with high mxid_age(relminmxid). "
            f"Top: table='{top.get('schema_name', 'public')}.{top.get('table_name', '?')}' "
            f"mxid_age={mxid_age:,} ({mxids_left:,} MXIDs until limit) "
            f"size={top.get('table_size_mb', 0):.0f}MB. "
            f"MXID exhaustion can cause write failures or emergency anti-wraparound "
            f"behaviour when PostgreSQL cannot safely allocate or age MultiXact IDs. "
            f"Candidate action: confirm autovacuum is able to scan the table, then run "
            f"a controlled VACUUM (with FREEZE only if near the critical threshold). "
            f"Consider table-level autovacuum settings (autovacuum_multixact_freeze_max_age, "
            f"autovacuum_vacuum_cost_delay) only after DBA review."
        )

    if not parts:
        return "PostgreSQL visibility horizon blocker: no significant findings."

    # D13 correlation prefix
    prefix = ""
    if d13_active:
        prefix = (
            "CRITICAL — D13 XID wraparound is ALSO active. "
            "These horizon blockers are preventing autovacuum from resolving it. "
            "Address D15 objects first, then re-examine D13 XID age. | "
        )

    return prefix + " | ".join(parts)
