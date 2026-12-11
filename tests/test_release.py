# -*- coding: utf-8 -*-
"""Release contract: single source of truth for the version = `local_llm.__version__`; CHANGELOG.md must have a section for the current version (criteria in `devtools/lib/release.py`).

Callers pin this package by git tag; a tag that disagrees with the package version / release notes = callers do not know what to do when upgrading.
When a `vX.Y.Z` tag is pushed, `githooks/pre-push` checks **that commit** again (tag == __version__ and the section exists).
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.join(REPO, "src"))

import release as R  # noqa: E402

import local_llm  # noqa: E402


def test_current_version_has_a_changelog_section():
    """Name the Break: __version__ changed without a CHANGELOG section / version not X.Y.Z -> red."""
    changelog = R.read_changelog(REPO)
    assert R.version_problems(local_llm.__version__, changelog) == []


def test_version_literal_matches_the_imported_package():
    """pre-push extracts the version **statically** from source (no import of the pushed code) -- what it extracts must be exactly what import yields."""
    assert R.version_from_init(R.read_init(REPO)) == local_llm.__version__


def test_judgements_have_teeth():
    assert R.version_problems("0.1.0", "# Changelog\n\n## 0.1.0\n") == []
    assert R.version_problems("0.1.0", "## 0.0.9\n")
    assert R.version_problems("0.1", "## 0.1\n")
    assert R.version_problems("0.1.0", None)
    assert R.version_problems(None, "## 0.1.0\n")
