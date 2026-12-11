# -*- coding: utf-8 -*-
"""lint: every pitfall in `docs/pitfalls/` has a machine lock that **actually runs** (checks in `devtools/lib/pitfalls.py`; format in `docs/pitfalls/README.md`).

The first test is load-bearing (the whole repo is clean); the rest are teeth: seed a bad card directory and each leg must catch its own case.
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))

import pitfalls as PF  # noqa: E402

GOOD_TESTS = '''\
def test_real():
    assert True


def helper():
    return 1


class TestBox:
    def test_inside(self):
        assert True


def test_outer():
    def test_nested():
        pass
    # test_in_comment
    s = "def test_in_string(): pass"
    assert s
'''


def _seed(tmp_path, cards, *, readme="Format guide\n", tests=None, extra=None):
    """Seed a minimal "repo" in tmp_path: `docs/pitfalls/<area>/<card>` (keys of `cards` include the area dir), `tests/<file>`, other files."""
    files = {"docs/pitfalls/README.md": readme, "docs/pitfalls/serve/README.md": "Area index\n",
             "tests/test_a.py": GOOD_TESTS}
    files.update({"docs/pitfalls/" + k: v for k, v in cards.items()})
    files.update(tests or {})
    files.update(extra or {})
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return str(tmp_path)


def test_real_repo_pitfalls_are_all_locked():
    """★ Load-bearing. Name the Break: a new card without a lock / a locked test deleted or renamed / a card named in a code comment never written -> red."""
    found = PF.scan(REPO)
    assert found == [], PF.deny_text(found)


def test_scan_sees_the_real_pitfalls():
    """The test above is vacuously green if directory listing collapses -- the three cards named in code are listed independently here."""
    files = PF.pitfall_files(REPO)
    for must in ("agent/agent-clients-judge-retry-by-message-text.md", "internal/macos-memory-level-misses-metal.md",
                 "client/token-estimate-not-bytes-over-4.md"):
        assert must in files, must
    assert not any(f.endswith("README.md") for f in files) and len(files) >= 30


def test_each_leg_fires_on_a_seeded_bad_pitfall_dir(tmp_path):
    """Name the Break: drop any leg (bad-name / no-lock / lock-line-without-ref / missing-test-file / unparsable-test-file /
    missing-test-function / not-a-test / dangling-mention) -> that case is missed -> red. Each bad card makes exactly one mistake."""
    ok = "Lock: tests/test_a.py::test_real\n"
    cards = {
        "serve/good.md": "# Good\n\n## Locks\n- Lock: tests/test_a.py::test_real -- guards what\n- Lock: tests/test_a.py::TestBox::test_inside\n",
        "serve/Bad_Name.md": ok,
        "serve/no-lock.md": "# Prose only\n\n## Locks\nSee test tests/test_a.py::test_real (this line does not start with `Lock:`, so it does not count)\n",
        "serve/prose-lock.md": ok + "Lock: none, we rely on this card\n",
        "serve/missing-file.md": "Lock: tests/test_nope.py::test_x\n",
        "serve/missing-func.md": "Lock: tests/test_a.py::test_gone\n",
        "serve/not-a-test.md": "Lock: tests/test_a.py::helper\n",
        "serve/unparsable.md": "Lock: tests/test_broken.py::test_x\n",
    }
    repo = _seed(tmp_path, cards, tests={"tests/test_broken.py": "def test_x(:\n"},
                 extra={"src/mod.py": "# pitfall: see docs/pitfalls/serve/ghost.md; old form docs/pitfalls/good.md also dangles; "
                                      "placeholder docs/pitfalls/<area>/<topic>.md is not judged; docs/pitfalls/serve/good.md exists\n",
                        "AGENTS.md": "see docs/pitfalls/README.md and docs/pitfalls/serve/README.md\n"})
    got = sorted((f["kind"], f["path"]) for f in PF.scan(repo))
    assert got == sorted([
        ("bad-name", "docs/pitfalls/serve/Bad_Name.md"),
        ("no-lock", "docs/pitfalls/serve/no-lock.md"),
        ("lock-line-without-ref", "docs/pitfalls/serve/prose-lock.md"),
        ("missing-test-file", "docs/pitfalls/serve/missing-file.md"),
        ("missing-test-function", "docs/pitfalls/serve/missing-func.md"),
        ("not-a-test", "docs/pitfalls/serve/not-a-test.md"),
        ("unparsable-test-file", "docs/pitfalls/serve/unparsable.md"),
        ("dangling-mention", "src/mod.py"),
        ("dangling-mention", "src/mod.py"),
    ]), got
    txt = PF.deny_text(PF.scan(repo))
    assert "serve/ghost.md" in txt and "docs/pitfalls/good.md" in txt


def test_lock_refs_are_matched_by_ast_not_by_substring(tmp_path):
    """A test name that only appears in a comment / a string / nested inside another test function (pytest cannot collect it) is not a lock.
    Name the Break: find the def by substring -> red."""
    cards = {"comment.md": "Lock: tests/test_a.py::test_in_comment\n", "string.md": "Lock: tests/test_a.py::test_in_string\n",
             "nested.md": "Lock: tests/test_a.py::test_nested\n", "lock.md": "Lock: tests/test_a.py::test_real\n",
             "class-free.md": "Lock: tests/test_a.py::test_inside\n"}
    repo = _seed(tmp_path, {}, extra={"docs/pitfalls/client/" + k: v for k, v in cards.items()})
    got = sorted((f["kind"], f["path"]) for f in PF.scan(repo))
    assert got == [("missing-test-function", "docs/pitfalls/client/class-free.md"),
                   ("missing-test-function", "docs/pitfalls/client/comment.md"),
                   ("missing-test-function", "docs/pitfalls/client/nested.md"),
                   ("missing-test-function", "docs/pitfalls/client/string.md")], got


def test_a_clean_seeded_dir_passes_and_one_line_may_carry_several_locks(tmp_path):
    """Name the Break: only the first of two locks on a line counted / class-method form not recognized / no-space form rejected / area index mention flagged as dangling -> this clean dir goes red."""
    cards = {"docs/pitfalls/agent/two-on-a-line.md": "- Lock: tests/test_a.py::test_real · tests/test_a.py::TestBox::test_inside\n",
             "docs/pitfalls/agent/ascii-colon.md": "Lock:tests/test_a.py::test_outer\n"}
    repo = _seed(tmp_path, {}, extra=dict(cards, **{
        "docs/design/x.md": "card docs/pitfalls/agent/two-on-a-line.md; area index docs/pitfalls/serve/README.md\n"}))
    assert PF.scan(repo) == []
    assert [len(refs) for _ln, _line, refs in PF.lock_lines(cards["docs/pitfalls/agent/two-on-a-line.md"])] == [2]
