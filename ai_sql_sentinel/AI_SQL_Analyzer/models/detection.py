"""
Dataclasses for detection results.

Status: planned for a future release.

When implemented this module will provide typed dataclasses that replace
the plain dicts currently passed between detectors and the analysis loop
in detect_issues.py.  Moving to typed models will:

  - Make IDE auto-complete work across detector → analysis → storage
  - Enforce required fields at construction time rather than at usage time
  - Simplify tests — construct a DetectionResult instead of building a dict

Planned dataclasses:

    @dataclass
    class DetectionResult:
        issue_type:   str
        job_name:     str
        current:      float           # seconds (recent run / score)
        baseline:     float           # seconds (historical baseline / 0 for resource)
        description:  str
        query_data:   pd.DataFrame
        block_df:     pd.DataFrame
        resource_df:  pd.DataFrame | None
        event_start:  datetime | None
        event_end:    datetime | None
        severity_score: int           # Detector 8 severity (0 for other detectors)

Until this module is implemented, detection results are plain dicts.
The public contract (key names and types) is documented above so that
future migration is a matter of swapping dict literals for dataclass
constructors with no logic changes.
"""

# TODO: implement DetectionResult dataclass (see docstring above)
