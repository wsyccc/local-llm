# -*- coding: utf-8 -*-
"""doclayers -- criteria for "navigation docs for agents can be **read in one Read**" + "which md files count as design docs".

Ported from the dev harness's `lib/doclayers.py` (the harness's AGENTS.md grew to 1MB with a 49k-character line; agents physically could not read it,
and a read gate could only prove "opened", not "read"). lint = `tests/test_doc_layers.py`; rules = `docs/design/doc-layers.md`.

## Where the numbers come from (measured on the Claude Code Read tool)
- Mixed, mostly-CJK docs ≈ 2.13 bytes / token; a single Read is capped at 25,000 tokens => about 53KB fits.
  `MAX_BYTES = 40_000` (≈ 18.8k tokens) leaves about 25% headroom for denser content.
- Read truncates lines longer than 2000 characters => `MAX_LINE_CHARS = 2_000`.
- Without a limit, Read only reads the first 2000 lines by default => `MAX_LINES = 1_500` (a third leg added in this repo, 25% headroom).
Simplified away (in the harness): SessionStart injection length, frozen snapshot pages -- this repo has no such layers.
★ Design decision ("split it and add an index when it is too long to read"): **every file the read gate requires reading fully** (knowledge-base top index, area indexes, area design docs,
list in `kb.size_governed`) is also under size + line-count + line-length control -- anything the read gate makes you read fully must fit in one Read;
the counterpart of an "orphaned page check" is `kb.scan`'s `orphan-doc` (every design doc must belong to some area).
"""
from __future__ import annotations

import fnmatch
import os
from typing import Dict, List

READ_TOKEN_CAP = 25_000
MEASURED_BYTES_PER_TOKEN = 2.13
READ_DEFAULT_LINES = 2_000
MAX_BYTES = 40_000
MAX_LINE_CHARS = 2_000
MAX_LINES = 1_500

GUIDE = "docs/design/doc-layers.md"
#: Navigation layer under size + line-count + line-length control (the files every session reads in full). Knowledge-base files: see `size_governed`.
SIZE_GOVERNED = ("AGENTS.md", "REVIEW_GUIDE.md", GUIDE)
#: Navigation layer = md files that are not design docs (changing only them does not satisfy docs-sync).
NAV_LAYER = ("AGENTS.md", "REVIEW_GUIDE.md", "CHANGELOG.md", "README.md")
#: Design docs are only md files under `docs/`; `docs/pitfalls/` (reusable pitfalls = knowledge cards) are not design docs.
FEATURE_DOC_ROOT = "docs/"
#: The knowledge-base top index is generated navigation (`devtools/kb render`), not a design doc -- a mere render must not satisfy docs-sync.
NOT_FEATURE_DOC = ("docs/pitfalls/**", "docs/README.md")
#: Directories skipped when scanning md (runtime / deps / build output).
SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "build", "dist",
                       ".claude"})


def _norm(relpath: str) -> str:
    rp = os.path.normpath(relpath or "").replace(os.sep, "/")
    return rp[2:] if rp.startswith("./") else rp


def _seg_match(pattern: str, relpath: str) -> bool:
    """Glob match by path segment (`*` does not cross `/`; `**` = zero or more segments; a trailing `**` eats at least one)."""
    ps, rs = pattern.split("/"), relpath.split("/")

    def m(i: int, j: int) -> bool:
        if i == len(ps):
            return j == len(rs)
        if ps[i] == "**":
            lo = 1 if i == len(ps) - 1 else 0
            return any(m(i + 1, k) for k in range(j + lo, len(rs) + 1))
        return j < len(rs) and fnmatch.fnmatchcase(rs[j], ps[i]) and m(i + 1, j + 1)

    return m(0, 0)


def is_feature_doc(relpath: str) -> bool:
    """md files that count as "design doc updated" evidence: `docs/**.md`, and not in `NOT_FEATURE_DOC`."""
    rp = _norm(relpath)
    if not rp.endswith(".md") or not rp.startswith(FEATURE_DOC_ROOT):
        return False
    return not any(_seg_match(p, rp) for p in NOT_FEATURE_DOC)


def markdown_files(repo: str) -> List[str]:
    """All md files in the repo (relative, sorted). ⛔ Not via git: pre-push runs in a `git archive` copy with no .git."""
    out = []
    for dp, dns, fns in os.walk(repo):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for fn in fns:
            if fn.endswith(".md"):
                out.append(_norm(os.path.relpath(os.path.join(dp, fn), repo)))
    return sorted(out)


def file_findings(rel: str, text: str, *, size: bool) -> List[Dict]:
    """Violations of one file. `size=False` checks line length only (design docs: no size cap, but no lines that Read would truncate)."""
    out = []
    if size:
        n = len(text.encode("utf-8"))
        if n > MAX_BYTES:
            out.append({"path": rel, "kind": "too-big", "actual": n, "limit": MAX_BYTES, "line": 0})
        lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        if lines > MAX_LINES:
            out.append({"path": rel, "kind": "too-many-lines", "actual": lines, "limit": MAX_LINES, "line": 0})
    for i, line in enumerate(text.split("\n"), 1):
        if len(line) > MAX_LINE_CHARS:
            out.append({"path": rel, "kind": "line-too-long", "actual": len(line), "limit": MAX_LINE_CHARS,
                        "line": i})
    return out


def size_governed(repo: str) -> List[str]:
    """All files under size + line-count + line-length control: navigation layer `SIZE_GOVERNED` ∪ knowledge-base docs the read gate requires (`kb.size_governed`)."""
    import kb  # noqa: PLC0415 -- kb also imports this module's limits; imported here to avoid a circular import
    out = list(SIZE_GOVERNED)
    out += [r for r in kb.size_governed(repo) if r not in out]
    return out


def scan(repo: str) -> List[Dict]:
    """Whole-repo scan: navigation layer + knowledge base get size + line-count + line-length checks; other md only line length. A governed file missing -> `missing`."""
    out = []
    governed = size_governed(repo)
    for rel in governed:
        p = os.path.join(repo, rel)
        if not os.path.isfile(p):
            out.append({"path": rel, "kind": "missing", "actual": 0, "limit": 0, "line": 0})
            continue
        with open(p, encoding="utf-8") as fh:
            out += file_findings(rel, fh.read(), size=True)
    for rel in markdown_files(repo):
        if rel in governed:
            continue
        with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as fh:
            out += file_findings(rel, fh.read(), size=False)
    return out


_WHY = {
    "too-big": "over the size limit (bytes) -- an agent cannot read it in one Read",
    "too-many-lines": "over the line limit -- Read without a limit only reads the first 2000 lines",
    "line-too-long": "a line over 2000 characters -- Read truncates that line",
    "missing": "navigation-layer file is missing",
}


def deny_text(findings: List[Dict]) -> str:
    lines = ["⛔ Docs exceed the \"an agent can read it in one go\" limits:"]
    for f in findings[:30]:
        where = "%s:%d" % (f["path"], f["line"]) if f["line"] else f["path"]
        lines.append("  - %s  %s (actual %s > limit %s)" % (where, _WHY.get(f["kind"], f["kind"]), f["actual"], f["limit"]))
    if len(findings) > 30:
        lines.append("  ...%d in total" % len(findings))
    lines.append("Fix: read `%s` -- details / history / measurements go into design docs (docs/design/<feature>.md); AGENTS.md / "
                 "REVIEW_GUIDE.md keep only a one-line pointer; break long lines at sentence ends. ⛔ Do not raise the limits or delete this lint." % GUIDE)
    return "\n".join(lines)
