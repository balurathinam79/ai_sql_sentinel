"""
Dataclasses for persisted incidents.

Status: planned for a future release.

When implemented this module will provide typed dataclasses that mirror
the dbo.Incidents schema in SQL Server, making it explicit what fields
are stored and making IDE support work end-to-end.

Planned dataclass:

    @dataclass
    class PersistedIncident:
        incident_id:        int           # auto-assigned by SQL Server IDENTITY
        incident_type:      str           # e.g. "job_slowdown", "deadlock"
        job_name:           str
        current_duration:   float | None  # seconds
        baseline_duration:  float | None  # seconds
        root_cause:         str           # AI-generated, max 500 chars
        confidence_score:   float         # 0.0–1.0
        evidence:           list[str]     # JSON array stored as NVARCHAR(MAX)
        recommended_actions: list[str]    # JSON array stored as NVARCHAR(MAX)
        ai_model:           str           # e.g. "claude-sonnet-4-20250514"
        event_start:        datetime | None
        event_end:          datetime | None
        created_at:         datetime      # populated by SQL Server DEFAULT

Until this module is implemented, incident data flows as plain dicts
through store_incident() in AI_SQL_Analyzer/persistence/storage.py.
The column names and types above match the dbo.Incidents DDL exactly.
"""

# TODO: implement PersistedIncident dataclass (see docstring above)
