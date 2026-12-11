# -*- coding: utf-8 -*-
"""release -- the two release criteria (pure functions): single source of truth for the version = `local_llm.__version__`; every version has a CHANGELOG.md section.

Callers: `githooks/pre-push` (when pushing a `vX.Y.Z` tag: tag == `__version__` in that commit, and that commit's
CHANGELOG.md has `## X.Y.Z`), `tests/test_release.py` (the current version in the worktree must have a CHANGELOG section).
Callers pin this package by git tag (pip install git+...@vX.Y.Z) -- a tag that disagrees with the package version = the installed package reports a false version.
"""
from __future__ import annotations

import ast
import os
import re

TAG_RE = re.compile(r"^v(?P<ver>\d+\.\d+\.\d+)$")
#: Looks like a release tag but has the wrong shape (`v1.2` / `v1.2.3-rc`) -> rejected: pinning callers only accept vX.Y.Z.
TAG_LIKE_RE = re.compile(r"^v\d")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


INIT_REL = "src/local_llm/__init__.py"
CHANGELOG_REL = "CHANGELOG.md"


def _read(path: str):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def read_init(repo: str) -> str:
    return _read(os.path.join(repo, INIT_REL)) or ""


def read_changelog(repo: str):
    """Full CHANGELOG.md text; missing -> None."""
    return _read(os.path.join(repo, CHANGELOG_REL))


def version_from_init(src: str):
    """`__init__.py` source -> the `__version__` literal; absent / not a string literal -> None (⛔ no import, no code execution)."""
    try:
        tree = ast.parse(src or "")
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__"
                                                for t in node.targets):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return node.value.value
    return None


def changelog_versions(text: str) -> list:
    """`## X.Y.Z` section headings in CHANGELOG.md (optional `[` `]` / `v` prefix / trailing date) -> version list (order kept)."""
    out = []
    for line in (text or "").splitlines():
        m = re.match(r"^##\s+\[?v?(\d+\.\d+\.\d+)\]?(?:\s|$)", line)
        if m:
            out.append(m.group(1))
    return out


def version_problems(version, changelog_text) -> list:
    """Current version -> list of problems (empty = fine)."""
    out = []
    if not version:
        out.append("cannot get local_llm.__version__ (src/local_llm/__init__.py must contain `__version__ = \"X.Y.Z\"`)")
        return out
    if not VERSION_RE.match(version):
        out.append("__version__ = %r is not of the X.Y.Z shape" % version)
    if changelog_text is None:
        out.append("no CHANGELOG.md")
    elif version not in changelog_versions(changelog_text):
        out.append("CHANGELOG.md has no `## %s` section (every release adds one: what changed, what callers must do)" % version)
    return out


def tag_problems(tag: str, version, changelog_text) -> list:
    """Criteria when pushing a tag. Non-release tags (not v + digit) -> []."""
    if not TAG_LIKE_RE.match(tag or ""):
        return []
    m = TAG_RE.match(tag)
    if not m:
        return ["tag %s looks like a release tag but is not of the vX.Y.Z shape" % tag]
    out = []
    if version != m.group("ver"):
        out.append("tag %s != local_llm.__version__ = %r in that commit (bump __version__ + CHANGELOG first, commit, then tag)"
                   % (tag, version))
    out += [p for p in version_problems(m.group("ver"), changelog_text) if "CHANGELOG" in p]
    return out
