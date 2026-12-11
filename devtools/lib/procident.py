# -*- coding: utf-8 -*-
"""procident -- criteria for "this command finds other people's processes **by cmdline substring / process name**" (pure functions, no IO).

Ported from family 1 of the dev harness's `lib/procident.py` (select by substring / name). The bug (seen for real): on a shared host `pkill -f pytest`
killed a co-resident agent's full pytest run with exit 144; `pkill -f playwright` killed someone's 22-hour process;
`until ! pgrep -f X` is always false (the looping shell's own cmdline contains X). This repo's hosts also run resident engines
(pm2-managed engine / proxy) -- one `pkill -f mlx` / `killall python3` takes the live service down.

Three tiers:
  ① `pkill`: not selecting by a pid-type identity (`-P <ppid>` / `-g` / `-s` / purely numeric pattern) -> hit (both `-f substring` and bare names);
  ② `killall <name>` -> hit;
  ③ `pgrep`: one-off diagnostics pass; **inside an `until` / `while` condition** -> hit (a wait that is always false).
Not ported: the harness's family 2 (killing a literal pid but leaving orphans / hitting someone else's process; needs a live process table + session ownership).
Known gaps (command word not in this string): `kill $(pgrep -f X)`, `pgrep -f X | xargs kill`, `bash -c "pkill -f X"`, `ssh h 'pkill ...'`.
Failure direction: lexically undecidable -> empty list (allow).
"""
from __future__ import annotations

import os
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import shelllex as _SL  # noqa: E402

KILL_CMDS = frozenset({"pkill", "killall"})
QUERY_CMDS = frozenset({"pgrep"})
LOOP_KEYWORDS = frozenset({"until", "while"})
_PID_VALUE_OPTS = frozenset({"-P", "--parent", "-s", "--session", "-g", "--pgroup"})


def _selects_by_pid(args: list) -> bool:
    pats = []
    for a in args:
        if a in _PID_VALUE_OPTS:
            return True
        if a.startswith("--") and "=" in a and a.split("=", 1)[0] in _PID_VALUE_OPTS:
            return True
        if a.startswith("-"):
            continue
        pats.append(a)
    return bool(pats) and all(p.isdigit() for p in pats)


def _patterns(args: list) -> list:
    return [a for a in args if not a.startswith("-")]


def bare_kill_by_substring(cmd: str) -> list:
    """-> hits `[{kind, cmd, patterns, why}]` (empty = allow)."""
    try:
        stream = _SL.segment_stream(cmd or "")
    except Exception:  # noqa: BLE001
        return []
    hits = []
    for kind, val in stream or []:
        if kind != "seg":
            continue
        seg = list(val)
        stripped = _SL.strip_prefix(seg)
        if not stripped:
            continue
        name = os.path.basename(stripped[0])
        head = seg[:len(seg) - len(stripped)]
        args = _SL.strip_redirs(list(stripped[1:]))
        if name in KILL_CMDS:
            if _selects_by_pid(args):
                continue
            pats = _patterns(args)
            if not pats:
                continue
            hits.append({"kind": "kill", "cmd": name, "patterns": pats,
                         "why": ("`-f <substring>`" if "-f" in args else "by process name") + " selects **everyone's** processes"})
        elif name in QUERY_CMDS:
            if not any(t in LOOP_KEYWORDS for t in head) or _selects_by_pid(args):
                continue
            hits.append({"kind": "loop_query", "cmd": name, "patterns": _patterns(args),
                         "why": "`pgrep` inside an `until`/`while` condition -- the looping shell's own cmdline "
                                "contains that substring => the condition is always false and it spins forever"})
    return hits


def describe(hits: list) -> str:
    return "\n".join("  · `%s` pattern %s -- %s" % (h["cmd"], " ".join("`%s`" % p for p in h["patterns"]) or "(none)",
                                                h["why"]) for h in hits)


DENY_HEAD = ("⛔ Do not find processes **by cmdline substring / process name** -- you select **everyone's** (resident engines / proxies on the host, "
             "other agents' tests), not just the ones you started.")
DENY_REMEDY = """
## Right path
1. Child processes you start: give them their own process group at start (`subprocess.Popen(..., start_new_session=True)`),
   and reap with `os.killpg(proc.pid, signal.SIGTERM)`; this repo has one ready-made: `local_llm._internal.proctree`.
2. Resident services (engine / proxy): go through pm2 (`pm2 restart <app name>`, app names in the `pm2` block of deploy/<host>/serve.json),
   ⛔ never kill the process directly.
3. If you really must reap exactly one: take a look with `pgrep -fl '<substring>'` (one-off diagnostics pass) -> **pick by hand** the pid that is really yours -> `kill <pid>`.
   ⛔ Do not write `kill $(pgrep -f ...)` / `pgrep -f ... | xargs kill` (the same substring match in another spelling).
Wait for something to finish: run it in the foreground, or wait for a file / receipt to appear; not `until ! pgrep ...`. Design doc: docs/design/dev-gates.md.
"""
