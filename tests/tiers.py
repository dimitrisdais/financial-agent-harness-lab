"""Test tiers.

The full offline suite is the default and runs every test:

    python -B -m unittest discover -s tests

`FAHL_QUICK_TESTS=1` skips the tests marked `@slow` (end-to-end campaign workflows and the end-to-end targeted
session). Use it to check ordinary code changes;
run the full suite before a campaign or a release.
"""
import os
import unittest

QUICK = os.environ.get("FAHL_QUICK_TESTS") == "1"


def slow(reason):
    return unittest.skipIf(QUICK, f"slow ({reason}); runs in the full suite")
