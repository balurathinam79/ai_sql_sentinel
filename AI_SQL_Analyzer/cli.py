"""
AI SQL Analyzer — CLI entrypoint.

Status: planned for a future release.

When implemented this module will provide a stable, pip-installable
command-line interface as an alternative to running detect_issues.py
directly from the project root.  The entry point will be registered in
pyproject.toml as:

    [project.scripts]
    ai-sql-analyzer = "AI_SQL_Analyzer.cli:main"

Until then, use the project root script directly:

    python detect_issues.py [--demo] [--date YYYY-MM-DD] [--no-ai] ...

No action is performed when this module is imported or executed.
"""

# TODO (next milestone):
#   1. Import and call detect_issues.main() after argument forwarding
#   2. Register console_scripts entry point in pyproject.toml
#   3. Add --config flag to load a named .env profile
#   4. Add --output json|text flag for CI/CD pipeline integration


def main() -> None:
    """CLI stub — not yet implemented.  See module docstring for roadmap."""
    print(
        "ℹ️  The packaged CLI is not yet enabled.\n"
        "   Run the tool directly with:\n"
        "       python detect_issues.py [--demo] [--no-ai] [--date YYYY-MM-DD]\n"
        "   See README.md §3 for the full command reference."
    )


if __name__ == "__main__":
    main()
