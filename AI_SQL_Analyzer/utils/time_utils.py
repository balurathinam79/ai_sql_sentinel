"""
Time and date helper utilities for AI SQL Analyzer.

Status: planned for a future release.

When implemented this module will centralise datetime manipulation
helpers used across the detection, historical replay, and suppression
modules.  All timezone-aware operations related to DB_UTC_OFFSET_HOURS
will live here.

Planned functions:

    def to_server_local(dt: datetime, utc_offset_hours: int) -> datetime:
        '''Convert a UTC datetime to SQL Server local time using the
        configured offset.  Used in historical mode to align snapshot
        timestamps with job history.'''

    def is_within_maintenance_window(
        dt: datetime,
        window_start: str | None,
        window_end: str | None,
    ) -> bool:
        '''Return True if dt falls within the configured maintenance
        window (supports midnight-crossing ranges).
        Currently implemented inline in detect_issues.py.'''

    def format_iso(dt: datetime) -> str:
        '''Return ISO-8601 string for use in AI prompt context sections.'''

Until this module is implemented, datetime helpers are inlined in
detect_issues.py and AI_SQL_Analyzer/quality/suppression.py.
"""

# TODO: implement time helper functions (see docstring above)
