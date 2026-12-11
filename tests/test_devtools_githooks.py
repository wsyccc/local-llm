# -*- coding: utf-8 -*-
"""githooks/ end to end: temp repo + `core.hooksPath githooks` + real `git commit` / real `git push` to a local bare remote.

Locked: pre-commit rejects a detached HEAD; commit-msg's docs-sync judges the index git will really commit + the real message;
pre-push runs **the pushed content** (git archive copy), refuses when red, cannot be disabled via env, and checks version and CHANGELOG when pushing release tags.
"""
from __future__ import annotations

import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import devtools_kit as K  # noqa: E402
import prepush as PP  # noqa: E402
import release as R  # noqa: E402

GREEN_TEST = "def test_ok():\n    assert 1 + 1 == 2\n"
RED_TEST = "def test_red():\n    assert 1 + 1 == 3\n"
BASE = {
    "src/local_llm/__init__.py": '__version__ = "0.2.0"\n',
    "CHANGELOG.md": "# Changelog\n\n## 0.2.0\n\n- x\n",
    "docs/design/serve.md": "# s\n",
    "src/local_llm/cli.py": 'p.add_argument("--json")\n',
    "pytest.ini": "[pytest]\ntestpaths = tests\naddopts = -q -p no:cacheprovider\n",
    "tests/test_ok.py": GREEN_TEST,
}


@pytest.fixture()
def hooked(tmp_path):
    env = K.git_env(str(tmp_path))
    repo = str(tmp_path / "r")
    os.makedirs(repo)
    K.copy_devtools(repo)
    venv = os.path.join(REPO, ".venv")
    os.symlink(venv, os.path.join(repo, ".venv"))
    K.write(repo, ".gitignore", ".venv\n__pycache__/\n")
    K.init_repo(repo, env, BASE)
    K.git(repo, "config", "core.hooksPath", "githooks", env=env)
    remote = str(tmp_path / "remote.git")
    K.git(str(tmp_path), "init", "-q", "--bare", remote, env=env)
    K.git(repo, "remote", "add", "origin", remote, env=env)
    return repo, env


def test_pre_commit_refuses_detached_head(hooked):
    repo, env = hooked
    K.git(repo, "checkout", "-q", "--detach", "HEAD", env=env)
    K.write(repo, "docs/design/serve.md", "# s\nmore\n")
    r = K.git(repo, "commit", "-qam", "docs", env=env, check=False)
    assert r.returncode != 0 and "detached" in r.stderr
    K.git(repo, "switch", "-q", "-c", "bug/1", env=env)
    assert K.git(repo, "commit", "-qam", "docs", env=env, check=False).returncode == 0


def test_commit_msg_docs_sync_on_the_real_index(hooked, tmp_path):
    repo, env = hooked
    K.write(repo, "src/local_llm/rotate.py", "def rotate():\n    return 1\n")
    K.git(repo, "add", "src/local_llm/rotate.py", env=env)
    r = K.git(repo, "commit", "-qm", "feat: rotate", env=env, check=False)
    assert r.returncode != 0 and "new-code-file" in r.stderr and "Docs-Sync" in r.stderr
    msg = K.write(str(tmp_path), "m.txt", "feat: rotate\n\nDocs-Sync: n/a — internal helper, no external entry point\n")
    assert K.git(repo, "commit", "-q", "-F", msg, env=env, check=False).returncode == 0
    # `git commit <path>`: git swaps in a temporary index (GIT_INDEX_FILE) -- another staged file is not part of this commit, and the criteria must see it that way
    K.write(repo, "src/local_llm/cli.py", 'p.add_argument("--json")\np.add_argument("--fresh")\n')
    K.write(repo, "docs/design/serve.md", "# s\n\ndocs for --fresh\n")
    K.git(repo, "add", "docs/design/serve.md", env=env)
    r = K.git(repo, "commit", "-qm", "feat: fresh", "--", "src/local_llm/cli.py", env=env, check=False)
    assert r.returncode != 0 and "--fresh" in r.stderr, "only cli.py is committed; the staged serve.md is not this commit's doc"
    r = K.git(repo, "commit", "-qm", "feat: fresh", "--", "src/local_llm/cli.py", "docs/design/serve.md",
              env=env, check=False)
    assert r.returncode == 0, r.stderr


def test_commit_msg_does_not_regate_a_merge(hooked, tmp_path):
    """A merge commit's index diff = commits on the merged line that already passed the gate; judging again would force docs for others' changes (merges get stuck)."""
    repo, env = hooked
    K.git(repo, "switch", "-q", "-c", "feature/1", env=env)
    K.write(repo, "src/local_llm/rotate.py", "def rotate():\n    return 1\n")
    K.git(repo, "add", "-A", env=env)
    K.git(repo, "commit", "-qm", "feat: rotate", "-m", "Docs-Sync: n/a — internal function, no external entry point yet", env=env)
    K.git(repo, "switch", "-q", "main", env=env)
    K.write(repo, "docs/design/other.md", "# o\n")
    K.git(repo, "add", "-A", env=env)
    K.git(repo, "commit", "-qm", "docs: other", env=env)
    r = K.git(repo, "merge", "--no-ff", "-m", "Merge feature/1", "feature/1", env=env, check=False)
    assert r.returncode == 0, r.stderr


def _push(repo, env, *args):
    return K.git(repo, "push", "origin", *args, env=env, check=False, timeout=600)


@pytest.mark.timeout(900)
def test_pre_push_runs_the_pushed_tree_and_cannot_be_switched_off(hooked):
    """Name the Break: pre-push does not run tests / runs the worktree instead of the pushed commit / honors PYTEST_ADDOPTS -> an assertion below goes red."""
    repo, env = hooked
    r = _push(repo, env, "main")
    assert r.returncode == 0 and "passed" in r.stderr, r.stderr
    K.write(repo, "tests/test_red.py", RED_TEST)
    K.git(repo, "add", "-A", env=env)
    K.git(repo, "commit", "-qm", "test: red", env=env)
    r = _push(repo, env, "main")
    assert r.returncode != 0 and "push refused" in r.stderr, r.stderr
    bad = dict(env, PYTEST_ADDOPTS="-k test_ok", SKIP_TESTS="1", PYTHON="/usr/bin/true")
    r = K.git(repo, "push", "origin", "main", env=bad, check=False, timeout=600)
    assert r.returncode != 0 and "push refused" in r.stderr, "env cannot disable pre-push"
    # delete the red test in the worktree without committing: the pushed content is still red -> still refused
    os.unlink(os.path.join(repo, "tests", "test_red.py"))
    r = _push(repo, env, "main")
    assert r.returncode != 0, "pre-push tested the worktree instead of the pushed commit"


@pytest.mark.timeout(900)
def test_pre_push_release_tag_must_match_version_and_changelog(hooked):
    repo, env = hooked
    assert _push(repo, env, "main").returncode == 0
    K.git(repo, "tag", "v0.3.0", env=env)
    r = _push(repo, env, "v0.3.0")
    assert r.returncode != 0 and "__version__" in r.stderr
    K.git(repo, "tag", "v0.2", env=env)
    r = _push(repo, env, "v0.2")
    assert r.returncode != 0 and "vX.Y.Z" in r.stderr
    K.git(repo, "tag", "v0.2.0", env=env)
    r = _push(repo, env, "v0.2.0")
    assert r.returncode == 0, r.stderr


@pytest.mark.timeout(900)
def test_pre_push_release_tag_must_be_on_remote_main(hooked):
    """Pitfall card release-tag-must-be-on-remote-main (seen for real: the remote had only the tag, no main => pip install by tag dies at
    `git rev-parse HEAD`). Name the Break: drop tag_on_main_problems / trust only the local origin/main / block even when main is in the same push -> red."""
    repo, env = hooked
    K.git(repo, "tag", "v0.2.0", env=env)
    r = _push(repo, env, "v0.2.0")
    assert r.returncode != 0 and "main" in r.stderr and "rev-parse HEAD" in r.stderr, "pushing a tag with no main on the remote must be blocked"
    r = _push(repo, env, "main", "v0.2.0")
    assert r.returncode == 0, "main in the same push: the tag's commit is on the pushed main -> allowed\n" + r.stderr
    # tag pointing at a branch commit not merged into main -> blocked
    K.git(repo, "switch", "-qc", "side", env=env)
    K.write(repo, "docs/design/serve.md", "# s\n\nside\n")
    K.git(repo, "commit", "-qam", "docs: side", env=env)
    K.git(repo, "tag", "-f", "v0.2.0", env=env)
    r = _push(repo, env, "-f", "refs/tags/v0.2.0")
    assert r.returncode != 0 and "is not on" in r.stderr, r.stderr


def test_pre_push_nothing_to_push_and_deletes_skip_tests(tmp_path):
    logs = []
    assert PP.run(str(tmp_path), "", log=logs.append) == 0 and "no tests run" in logs[-1]
    z = "0" * 40
    assert PP.run(str(tmp_path), "(delete) %s refs/heads/x %s\n" % (z, "a" * 40), log=logs.append) == 0


def test_judge_needs_a_real_green_report(tmp_path):
    """rc=0 is not enough: unreadable report / 0 cases / any failure all block (undecidable != exempt)."""
    ok = {"tests": 12, "failures": 0, "errors": 0, "skipped": 1}
    assert PP.judge_output(0, ok, False) == ""
    assert PP.judge_output(0, None, False) != ""
    assert PP.judge_output(0, dict(ok, tests=0), False) != ""
    assert PP.judge_output(0, dict(ok, errors=1), False) != ""
    assert PP.judge_output(1, ok, False) != ""
    assert PP.judge_output(0, ok, True) != ""
    xml = K.write(str(tmp_path), "j.xml", '<testsuites><testsuite tests="3" failures="1" errors="0" skipped="0"/>'
                                          '<testsuite tests="2" failures="0" errors="0" skipped="1"/></testsuites>')
    assert PP.junit_counts(xml) == {"tests": 5, "failures": 1, "errors": 0, "skipped": 1}
    assert PP.junit_counts(str(tmp_path / "missing.xml")) is None


def test_release_judgements():
    assert R.version_from_init('"""doc"""\n__version__ = "1.2.3"\n') == "1.2.3"
    assert R.changelog_versions("## 1.2.3 — 2026-10-24\n## [1.2.2]\n") == ["1.2.3", "1.2.2"]
    assert R.tag_problems("v1.2.3", "1.2.3", "## 1.2.3\n") == []
    assert R.tag_problems("v1.2.3", "1.2.4", "## 1.2.3\n")
    assert R.tag_problems("v1.2.3", "1.2.3", "## 1.2.2\n")
    assert R.tag_problems("nightly", None, None) == []
