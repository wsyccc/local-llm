# -*- coding: utf-8 -*-
"""lint: navigation docs can be "read by an agent in one Read" (criteria and limits in `devtools/lib/doclayers.py`; rules in `docs/design/doc-layers.md`)."""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import doclayers as DL  # noqa: E402


def test_real_repo_docs_fit_in_one_read():
    """Name the Break: stuff AGENTS.md / REVIEW_GUIDE.md past the limits, or write a line over 2000 characters in any md -> red."""
    found = DL.scan(REPO)
    assert found == [], DL.deny_text(found)


def test_scan_covers_what_it_claims():
    """The test above is vacuously green if the list globs are wrong / md enumeration collapses -- expected paths are listed independently here."""
    assert set(DL.SIZE_GOVERNED) == {"AGENTS.md", "REVIEW_GUIDE.md", "docs/design/doc-layers.md"}
    gov = DL.size_governed(REPO)
    for must in ("docs/README.md", "docs/pitfalls/serve/README.md", "docs/pitfalls/internal/README.md",
                 "docs/design/serve.md", "docs/design/client.md", "docs/models/qwen3.8-27b-8bit.md"):
        assert must in gov, "a knowledge-base doc the read gate requires is not under size control: %s" % must
    mds = DL.markdown_files(REPO)
    for must in ("AGENTS.md", "REVIEW_GUIDE.md", "docs/design/dev-gates.md", "docs/design/serve.md"):
        assert must in mds, must
    assert not any(m.startswith((".venv/", ".git/")) for m in mds)


def test_each_leg_fires_independently():
    """Name the Break: drop any of the too-big / too-many-lines / line-too-long legs -> red (each fixture triggers exactly one)."""
    big = ("x" * 99 + "\n") * (DL.MAX_BYTES // 100 + 1)                  # short lines, few of them: only over the size limit
    assert [f["kind"] for f in DL.file_findings("a.md", big, size=True)] == ["too-big"]
    many = "s\n" * (DL.MAX_LINES + 1)
    assert [f["kind"] for f in DL.file_findings("a.md", many, size=True)] == ["too-many-lines"]
    long_line = "ok\n" + "a" * (DL.MAX_LINE_CHARS + 1)
    got = DL.file_findings("a.md", long_line, size=False)
    assert [(f["kind"], f["line"]) for f in got] == [("line-too-long", 2)]
    assert DL.file_findings("a.md", "a" * DL.MAX_LINE_CHARS, size=True) == []
    assert DL.file_findings("a.md", big + "\n" + many, size=False) == []    # design-doc layer: no size check


def test_a_governed_knowledge_doc_that_outgrows_one_read_is_red(tmp_path):
    """Name the Break: knowledge-base docs (that the read gate requires) not under size control -> stays green even when too long to read in one go -> red."""
    import shutil
    repo = str(tmp_path / "r")
    for rel in DL.size_governed(REPO):
        src = os.path.join(REPO, rel)
        dst = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isfile(src):
            shutil.copy(src, dst)
    assert DL.scan(repo) == []
    with open(os.path.join(repo, "docs", "design", "serve.md"), "a", encoding="utf-8") as fh:
        fh.write(("x" * 269 + "\n") * (DL.MAX_BYTES // 270 + 2))
    assert [(f["path"], f["kind"]) for f in DL.scan(repo)] == [("docs/design/serve.md", "too-big")]


def test_limits_stay_inside_what_the_read_tool_can_read():
    """Name the Break: someone raises the limit beyond what one Read can take -> red (raising it = another "opened but never read")."""
    assert DL.MAX_BYTES / DL.MEASURED_BYTES_PER_TOKEN < DL.READ_TOKEN_CAP
    assert DL.MAX_LINES < DL.READ_DEFAULT_LINES
    assert DL.MAX_LINE_CHARS <= 2_000


def test_feature_doc_classification():
    """docs-sync's "design docs" are only docs/**.md (excluding docs/pitfalls); navigation / tests / md elsewhere do not count."""
    assert DL.is_feature_doc("docs/design/serve.md") and DL.is_feature_doc("./docs/models/x.md")
    for not_doc in ("AGENTS.md", "REVIEW_GUIDE.md", "CHANGELOG.md", "README.md", "docs/pitfalls/x.md",
                    "docs/pitfalls/serve/x.md", "docs/README.md", "tests/fixtures/x.md", "docs/design/serve.txt"):
        assert not DL.is_feature_doc(not_doc), not_doc


def test_deny_text_points_to_the_layer_guide():
    txt = DL.deny_text([{"path": "AGENTS.md", "kind": "too-big", "actual": 50_000, "limit": 40_000, "line": 0}])
    assert DL.GUIDE in txt and os.path.isfile(os.path.join(REPO, DL.GUIDE))
