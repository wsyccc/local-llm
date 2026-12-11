# -*- coding: utf-8 -*-
"""readgate -- read-gate checks: "before writing a file in this repo, has this session (the agent's own transcript) **fully read** what it must?"
The hook shell `devtools/hooks/read_gate.py` only does IO.

What must be read (`wanted`):
  · writing **any** file in this repo -> `AGENTS.md`;
  · writing code (`kb.is_code`: `src/` `bin/` `devtools/` `tests/` `deploy/` `githooks/` `.claude/` and a few root files, .md excluded)
    -> plus `REVIEW_GUIDE.md` + the **knowledge base**: top index + the changed area's index + that area's design docs (`kb.required_docs`;
    design decision: the developer agent must know the knowledge base, as a hard gate). A file missing from the repo (old checkout) is not required.

"Fully read" (`_full_read`, tightened after a lesson recorded in the harness as `read-gate-bash-mention-is-not-a-read`):
  · the Read tool on that file without offset / limit, or offset <= 1 and limit >= the file's line count (the size gate guarantees nav docs and the knowledge base fit in one Read);
  · a **whole-file** reader in Bash (`FULL_READERS`: cat / bat / nl / less / more / view) reading it -- segmented with `shelllex` and stripped down to the command word first.
  ⛔ "Mentioning the path" in a command does not count (`grep x AGENTS.md`, `sed -i ... AGENTS.md`, `head -5 AGENTS.md` are not full reads).

Ported from the harness's `claude/hooks/_hooklib.py` (resolve_transcript / structured tool_use scan) + `require-agents-read.py`
+ `require-reviewguide-read.py`. Three criteria born from incidents, kept verbatim:
  · **a subagent scans its own transcript**: the PreToolUse payload's `transcript_path` points at the **main session**; the subagent's own
    tool_use lives in `<session>/subagents/agent-<agent_id>.jsonl`. Without switching, a subagent that read the guide is still blocked;
    if it cannot be rebuilt -> fall back to the given path (only an improvement, never worse). agent_id containing `/` `\\` `..` is rejected (no traversal).
  · **only real tool_use counts** (Read's file_path / Bash's command), ⛔ never scan tool_result / text: the deny message
    prints the AGENTS.md path, which after exit 2 is fed back into the transcript as tool_result; scanning text = the hard gate only blocks once.
  · **nested worktrees** (another worktree inside this repo's directory, like `.claude/worktrees/<name>`): reading that tree's own copy counts.
No transcript / any exception -> allow (the hook writes a trace to stderr).
"""
from __future__ import annotations

import json
import os

import kb
import shelllex

WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
AGENTS = "AGENTS.md"
GUIDE = "REVIEW_GUIDE.md"
#: Writing here = writing code / changing gate wiring (single source of truth is `kb`; this is just an alias for old callers / tests).
CODE_PREFIXES = kb.CODE_PREFIXES
CODE_ROOT_FILES = kb.CODE_ROOT_FILES
#: Bash commands that "print the whole file" (basename of the command word). ⛔ Do not add head / tail / sed / grep: they only read part of it.
FULL_READERS = frozenset({"cat", "bat", "nl", "less", "more", "view"})


def resolve_transcript(data) -> str:
    """This agent's own transcript path (subagent -> `<session>/subagents/agent-<id>.jsonl`, only if it exists)."""
    if not isinstance(data, dict):
        return ""
    tp = data.get("transcript_path") or ""
    if not isinstance(tp, str):
        return ""
    aid = data.get("agent_id") or data.get("agentId") or ""
    if aid and isinstance(aid, str) and not ({"/", "\\"} & set(aid)) and ".." not in aid and tp.endswith(".jsonl"):
        sub = os.path.join(tp[:-len(".jsonl")], "subagents", "agent-%s.jsonl" % aid)
        if os.path.isfile(sub):
            return sub
    return tp


def tool_uses(transcript_path: str, names=None):
    """tool_use calls **actually made** in the transcript -> (tool name, input dict). ⛔ Only type == tool_use. Never raises."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return
    want = None if names is None else set(names)
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"tool_use"' not in line:
                    continue                      # prefilter is only for speed; the type check below is what excludes tool_result
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                content = (obj.get("message") or {}).get("content") if isinstance(obj, dict) else None
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    name = b.get("name") or ""
                    if want is not None and name not in want:
                        continue
                    inp = b.get("input")
                    yield name, (inp if isinstance(inp, dict) else {})
    except OSError:
        return


def rel_in_repo(path: str, repo: str):
    """The written file is inside this repo -> repo-relative path; otherwise None."""
    try:
        real, root = os.path.realpath(path), os.path.realpath(repo)
    except (OSError, ValueError):
        return None
    if not real.startswith(root + os.sep):
        return None
    return os.path.relpath(real, root).replace(os.sep, "/")


def nested_worktree_root(path: str, repo: str):
    """If the written file's git root is **another worktree nested** in this repo's directory -> its root; otherwise None."""
    root = os.path.realpath(repo)
    d = os.path.dirname(os.path.realpath(path))
    while d and d != os.path.dirname(d):
        if d == root:
            return None
        if os.path.exists(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return None


def needs_guide(rel: str) -> bool:
    """Does this repo-relative path count as "writing code" (-> also requires REVIEW_GUIDE.md and the knowledge base)."""
    return kb.is_code(rel)


def wanted(rel: str) -> list:
    """Docs that must be fully read before writing `rel` (repo-relative, ordered)."""
    out = [AGENTS]
    if needs_guide(rel):
        out.append(GUIDE)
        out += [d for d in kb.required_docs(rel) if d not in out]
    return out


def _line_count(path: str):
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    return data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)


def _int_or_none(v):
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return -1                                # wrong shape = not treated as a full read


def read_covers_file(inp: dict, path: str) -> bool:
    """Did one Read call cover the whole file: no offset / limit, or offset <= 1 and limit >= the file's line count."""
    off, lim = _int_or_none(inp.get("offset")), _int_or_none(inp.get("limit"))
    if off is not None and not (0 <= off <= 1):
        return False
    if lim is None:
        return True
    n = _line_count(path)
    return n is not None and lim >= n


def _resolve(tok: str, cwd: str) -> str:
    tok = os.path.expanduser(tok)
    if os.path.isabs(tok):
        return tok
    return os.path.join(cwd, tok) if cwd else ""


def bash_full_reads(cmd: str, cwd: str) -> set:
    """Files **fully read** by one Bash command (realpath set): each segment stripped to the command word; if the command is in `FULL_READERS`,
    its non-option arguments (redirects removed) are the files read. Lexically undecidable -> empty set (= not read; the gate errs toward blocking)."""
    out = set()
    segs = shelllex.segments(cmd or "")
    if not segs:
        return out
    for seg in segs:
        toks = shelllex.strip_prefix(seg)
        if not toks or os.path.basename(toks[0]) not in FULL_READERS:
            continue
        for t in shelllex.strip_redirs(toks[1:]):
            if not t or t.startswith("-"):
                continue
            p = _resolve(t, cwd)
            if not p:
                continue
            try:
                out.add(os.path.realpath(p))
            except (OSError, ValueError):
                continue
    return out


def read_in_transcript(transcript_path: str, doc: str, roots, cwd: str = "") -> bool:
    """Has this session fully read `<root>/<doc>` (any of roots). Accepted: a whole-file Read (`read_covers_file`); a Bash whole-file reader on it
    (`bash_full_reads`: absolute path / relative path resolved against cwd / the same file via a symlink)."""
    accepted = {}
    for r in roots:
        p = os.path.join(r, doc)
        try:
            accepted[os.path.realpath(p)] = p
        except (OSError, ValueError):
            pass
    for name, inp in tool_uses(transcript_path, ("Read", "Bash")):
        if name == "Read":
            fp = str(inp.get("file_path") or "")
            try:
                real = os.path.realpath(fp) if fp else ""
            except (OSError, ValueError):
                continue
            if real in accepted and read_covers_file(inp, real):
                return True
        else:
            cmd = str(inp.get("command") or "")
            if os.path.basename(doc) not in cmd:
                continue                          # prefilter is only for speed
            if bash_full_reads(cmd, cwd) & set(accepted):
                return True
    return False


def decide(data, repo: str) -> dict:
    """-> {"allow": bool, "missing": [doc...], "rel": relative path, "why": reason for allowing}. Pure decision + transcript read."""
    out = {"allow": True, "missing": [], "rel": "", "why": ""}
    if not isinstance(data, dict) or (data.get("tool_name") or "") not in WRITE_TOOLS:
        out["why"] = "not-a-write"
        return out
    ti = data.get("tool_input") or {}
    fp = str(ti.get("file_path") or ti.get("notebook_path") or "")
    if not fp:
        out["why"] = "no-path"
        return out
    if not os.path.isabs(fp):
        fp = os.path.join(str(data.get("cwd") or repo), fp)
    rel = rel_in_repo(fp, repo)
    if rel is None:
        out["why"] = "outside-repo"
        return out
    roots = [repo]
    wt = nested_worktree_root(fp, repo)
    if wt:
        roots.append(wt)
        rel = os.path.relpath(os.path.realpath(fp), wt).replace(os.sep, "/")
    out["rel"] = rel
    want = [d for d in wanted(rel) if any(os.path.isfile(os.path.join(r, d)) for r in roots)]
    if not want:
        out["why"] = "repo-has-no-guides"
        return out
    tp = resolve_transcript(data)
    if not tp or not os.path.isfile(tp):
        out["why"] = "no-transcript"
        return out
    cwd = str(data.get("cwd") or "")
    missing = [d for d in want if not read_in_transcript(tp, d, roots, cwd)]
    if missing:
        out.update(allow=False, missing=missing)
    else:
        out["why"] = "read"
    return out


def deny_text(res: dict, repo: str) -> str:
    miss = res["missing"]
    lines = ["⛔ Must read %s before write" % " + ".join(miss),
             "You are writing `%s` in this repo, but this session has not **fully read**:" % res["rel"]]
    for d in miss:
        lines.append("  - %s" % os.path.join(repo, d))
    lines.append("Read them first with the Read tool (no offset / limit; or Bash `cat <path>`), then write. AGENTS.md = repo navigation and hard gates; "
                 "REVIEW_GUIDE.md = iron rules and DoD for code changes; docs/README.md = knowledge-base top index; docs/pitfalls/<area>/README.md = "
                 "pitfalls of the changed area; the rest = that area's design docs.")
    lines.append("Which docs a path requires: devtools/kb which <path>. Design doc: docs/design/dev-gates.md §2.")
    return "\n".join(lines) + "\n"
