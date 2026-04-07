"""
Text and string helper utilities for AI SQL Analyzer.

Status: planned for a future release.

When implemented this module will centralise string-manipulation
helpers that are currently inlined across detect_issues.py and the
storage/prompt modules.  Extracting them here makes them independently
testable and removes duplication.

Planned functions:

    def truncate_sql(text: str, max_chars: int = 120) -> str:
        '''Truncate SQL text to max_chars, appending "..." if cut.
        Used to sanitise sql_text_prefix before AI calls.'''

    def hash_identifier(value: str) -> str:
        '''SHA-256 hash of value, returning first 8 hex chars.
        Used for login_name and host_name sanitisation.'''

    def redact_server_name(text: str) -> str:
        '''Replace server identifiers matching [A-Z]{2,}\\d{2,} with [SERVER].
        Used for program_name sanitisation.'''

    def format_duration(seconds: float) -> str:
        '''Convert seconds to human-readable string: "2m 34s", "47s", etc.
        Used in notification messages and quality report output.'''

Until this module is implemented, these operations are performed inline
in AI_SQL_Analyzer/ai/sanitization.py and detect_issues.py.
"""

# TODO: implement text helper functions (see docstring above)
