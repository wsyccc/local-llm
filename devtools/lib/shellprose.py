# -*- coding: utf-8 -*-
"""shellprose -- "will backticks in a Bash command eat the prose" (pure functions, for a PreToolUse hard gate).

Ported from the dev harness's `lib/shellprose.py`. The bug (twice in one day there): long text in double quotes containing markdown backticks
(`--root-cause "... `except Exception` ..."`) -> the shell first runs the backticks as **command substitution** -> that text is
already gone from the argv the tool receives, rc is still 0, and the tool cannot notice in principle. Same entry points here: `git commit -m "... `foo` ..."`,
`local-llm ask --instruction "... `x` ..."`.

Criterion (deliberately narrow, ~0 false positives): only in positions that **expand** (not in single quotes, not backslash-escaped), find paired backticks
whose first token is not a real command -> block (real command substitution like `` `date +%s` `` passes).
Heredocs in two tiers: `<<'EOF'` (body not substituted) ignored entirely; `<<EOF` (substituted) scanned.
When a prose-taking tool (`PROSE_SINKS`, criterion = it offers the `@file` alternative) is present, be strict: every expandable backtick is blocked.
Known limits: first token starting with `$` -> undecidable -> pass; `$(...)` is out of scope.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from typing import Callable, List, Optional

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import shelllex as _SL  # noqa: E402

_BUILTINS = {
    "cd", "pwd", "echo", "test", "true", "false", "export", "read", "set", "unset", "shift",
    "eval", "exec", "source", ".", "printf", "let", "local", "return", "trap", "wait", "type",
    "command", "builtin", "alias", "umask", "ulimit", "times", "jobs", "kill", "hash", "getopts",
    "if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac",
    "function", "select", "time", "[", "[[",
}

#: Tools that "take prose into argv" and **support `@file`** (here: `local-llm ask --instruction text|@file`,
#: criterion `local_llm.cli._read_arg`; locked by tests/test_devtools_shellprose.py). Both the CLI name and the module name are recognized.
PROSE_SINKS = frozenset({"local-llm", "local_llm"})
_PY_RE = re.compile(r"^python(?:\d+(?:\.\d+)?)?$")


def prose_sinks_invoked(cmd: str) -> frozenset:
    """Prose-taking tools that appear in command position (⛔ command position only; `grep local-llm x` does not count). Unparsable -> empty set (not strict)."""
    try:
        found = set()
        for seg in _SL.segments(cmd or "") or []:
            s = _SL.strip_prefix(_SL.strip_keywords(seg))
            if not s:
                continue
            name = os.path.basename(s[0])
            if name in PROSE_SINKS:
                found.add(name)
            if not _PY_RE.match(name):
                continue
            for i in range(1, len(s)):
                mod = ""
                if s[i] == "-m" and i + 1 < len(s):
                    mod = s[i + 1]
                elif s[i].startswith("-m") and len(s[i]) > 2 and not s[i].startswith("--"):
                    mod = s[i][2:]
                if mod:
                    if mod.split(".")[0] in PROSE_SINKS:
                        found.add(mod.split(".")[0])
                    break
        return frozenset(found)
    except Exception:  # noqa: BLE001
        return frozenset()


def _expandable_mask(cmd: str) -> List[bool]:
    """Whether a backtick at each character would expand: inside single quotes / `\\`-escaped -> False; **inside double quotes it still expands**."""
    out: List[bool] = []
    sq = dq = False
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and not sq and i + 1 < n:
            out.extend((False, False))
            i += 2
            continue
        if sq:
            out.append(False)
            if c == "'":
                sq = False
            i += 1
            continue
        if c == "'" and not dq:
            sq = True
            out.append(False)
            i += 1
            continue
        if c == '"':
            dq = not dq
        out.append(True)
        i += 1
    return out


def _heredoc_mask(body: str) -> List[bool]:
    """Unquoted heredoc body: quotes are not quotes; only `\\` stops substitution."""
    out: List[bool] = []
    i, n = 0, len(body)
    while i < n:
        if body[i] == "\\" and i + 1 < n:
            out.extend((False, False))
            i += 2
            continue
        out.append(True)
        i += 1
    return out


def _looks_like_command(body: str, is_command: Optional[Callable[[str], bool]] = None) -> bool:
    body = (body or "").strip()
    if not body:
        return False
    tok = body.split()[0].strip("(){};|&")
    if not tok or tok.startswith("$"):
        return True
    if tok in _BUILTINS:
        return True
    if is_command is not None:
        return bool(is_command(tok))
    if "/" in tok:
        return os.access(os.path.expanduser(tok), os.X_OK)
    return shutil.which(tok) is not None


def _collect(text: str, mask: List[bool], is_command, hits: List[str], *, strict: bool) -> None:
    open_at = -1
    for i, ch in enumerate(text):
        if ch != "`" or not mask[i]:
            continue
        if open_at < 0:
            open_at = i
        else:
            body = text[open_at + 1:i]
            if strict or not _looks_like_command(body, is_command):
                hits.append(body)
            open_at = -1


def suspicious_backticks(cmd: str, is_command: Optional[Callable[[str], bool]] = None) -> List[str]:
    """-> list of prose backtick contents the shell would eat (empty = fine). `is_command` is injectable (for unit tests)."""
    if not cmd or "`" not in cmd:
        return []
    try:
        scan = _SL.strip_heredocs(cmd, keep_lines=True)
        bodies = [cmd[r["start"]:r["end"]] for r in _SL.heredoc_regions(cmd) if r["expands"]]
    except Exception:  # noqa: BLE001
        scan, bodies = cmd, []
    strict = bool(prose_sinks_invoked(cmd))
    hits: List[str] = []
    if "`" in scan:
        _collect(scan, _expandable_mask(scan), is_command, hits, strict=strict)
    for body in bodies:
        if "`" in body:
            _collect(body, _heredoc_mask(body), is_command, hits, strict=strict)
    return hits


def explain(hits: List[str], sinks=()) -> str:
    shown = ", ".join("`%s`" % h[:60] for h in hits[:6])
    more = "" if len(hits) <= 6 else " (%d more)" % (len(hits) - 6)
    why = ""
    if sinks:
        why = ("\n★ This command calls **%s** -- it takes the text as argv, and the text inside backticks is replaced by the shell before it arrives;\n"
               "   so **every expandable backtick is blocked** for it (when prose quotes a command, the content is a real command). Pass long text via `@<file>`.\n"
               % "/".join(sorted(sinks)))
    return ("⛔ Backticks in this command will be **executed as command substitution** by the shell, and the text inside will be eaten:\n   " + shown + more + "\n"
            + why +
            "\nFixes (pick one):\n"
            "  · wrap long text in **single quotes** (backticks are literal inside single quotes): git commit -m 'fix <backtick>x<backtick> ...'\n"
            "  · write it to a file and pass that: git commit -F <file> / local-llm ask --instruction @<file>\n"
            "  · quote the heredoc terminator: cat > f <<'EOF' (an unquoted <<EOF still executes backticks in the body)\n"
            "  · if you really want command substitution -> use $(...); for a literal backtick in the content -> write \\`\n"
            "Design doc: docs/design/dev-gates.md.\n")
