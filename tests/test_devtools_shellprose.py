# -*- coding: utf-8 -*-
"""devtools/lib/shellprose: backticks in long double-quoted text get eaten by the shell as command substitution."""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.join(REPO, "src"))

import shellprose as S  # noqa: E402

_KNOWN = {"date", "git", "pwd", "ls"}


def _is_cmd(tok):
    return tok in _KNOWN


def test_prose_backticks_in_double_quotes_are_caught():
    """Name the Break: _expandable_mask treats double quotes as "no expansion" -> this goes red (the shape of two real incidents)."""
    assert S.suspicious_backticks('git commit -m "fix `isSelf` and `pw_login`"', _is_cmd) == ["isSelf", "pw_login"]


def test_single_quotes_escapes_and_real_substitution_pass():
    assert S.suspicious_backticks("git commit -m 'fix `isSelf`'", _is_cmd) == []
    assert S.suspicious_backticks('git commit -m "fix \\`isSelf\\`"', _is_cmd) == []
    assert S.suspicious_backticks('echo "built at `date +%s`"', _is_cmd) == []


def test_heredoc_two_tiers():
    """`<<EOF` bodies are still substituted (scan them); `<<'EOF'` bodies are literal (do not scan)."""
    assert S.suspicious_backticks("cat > f.md <<EOF\nsee `isSelf` here\nEOF", _is_cmd) == ["isSelf"]
    assert S.suspicious_backticks("cat > f.md <<'EOF'\nsee `isSelf` here\nEOF", _is_cmd) == []


def test_prose_sink_is_strict():
    """When a prose-taking tool (local-llm ask --instruction) is present, command-like backticks are blocked too (when prose quotes a command, the content is a command)."""
    cmd = 'local-llm ask --instruction "explain `git status` output" --caller c'
    assert S.suspicious_backticks(cmd, _is_cmd) == ["git status"]
    assert S.prose_sinks_invoked("python3 -m local_llm ask --instruction x") == {"local_llm"}
    assert S.prose_sinks_invoked("grep local-llm notes.md") == frozenset()


def test_prose_sinks_really_offer_the_at_file_way_out(tmp_path):
    """Membership criterion for PROSE_SINKS = it offers the `@file` alternative. Name the Break: cli._read_arg stops accepting @ -> red."""
    from local_llm import cli
    p = tmp_path / "instruction.txt"
    p.write_text("body `with backticks`", encoding="utf-8")
    assert cli._read_arg("@" + str(p)) == "body `with backticks`"
    assert "@" in S.explain(["x"], {"local-llm"})
