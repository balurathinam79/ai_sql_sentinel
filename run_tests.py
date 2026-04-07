#!/usr/bin/env python3
"""
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
AI_SQL_Analyzer — Test Runner
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Usage (from the project root directory):
    python run_tests.py                 # run all tests, verbose output
    python run_tests.py -v              # same, explicit verbose flag
    python run_tests.py -k sanitize     # run only tests matching "sanitize"
    python run_tests.py -k detectors    # run only detector tests

No external dependencies required — uses Python stdlib unittest only.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import sys
import unittest

# ── Optional: simple -k "keyword" filter ─────────────────────────────────────
keyword = None
if "-k" in sys.argv:
    idx = sys.argv.index("-k")
    if idx + 1 < len(sys.argv):
        keyword = sys.argv[idx + 1].lower()
        # Remove -k <kw> from argv so unittest doesn't choke on them
        sys.argv = sys.argv[:idx] + sys.argv[idx + 2:]

loader = unittest.TestLoader()
suite  = loader.discover(start_dir="tests", pattern="test_*.py")

if keyword:
    def _filter(s, kw):
        filtered = unittest.TestSuite()
        for test in s:
            if isinstance(test, unittest.TestSuite):
                sub = _filter(test, kw)
                if sub.countTestCases() > 0:
                    filtered.addTest(sub)
            elif kw in str(test).lower():
                filtered.addTest(test)
        return filtered
    suite = _filter(suite, keyword)

runner = unittest.TextTestRunner(verbosity=2)
result = runner.run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
