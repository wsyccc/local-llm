# -*- coding: utf-8 -*-
"""Locate node-ecosystem executables (`node` / `npm` / `pm2`) + an env that can actually run pm2 (strips the Claude session family, `SESSION_ENV_TOKENS`).

Non-interactive / non-login environments (ssh, launchd, processes started by pm2) **do not source nvm / profile**, so these commands are often not on the default PATH.
Order: PATH -> `~/.local/bin` -> `~/.nvm/versions/node/*/bin` (highest version number wins, ⛔ not string order: "v24.3.0" > "v24.21.0" is an illusion).
Not found -> None (the caller reports it loudly, ⛔ never silently fall back to the bare name).
"""
from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
from typing import List, Mapping, Optional

#: node IPC keys pm2 injects into children it starts: inheriting them makes the `pm2` node script believe it has an IPC channel.
NODE_IPC_KEYS = ("NODE_CHANNEL_FD", "NODE_CHANNEL_SERIALIZATION_MODE")

#: Name fragments of the Claude Code session env family. When pm2 is invoked from a Claude session (or a script started by one), these keys get frozen into
#: long-running apps and stay attached to the service forever (observed on friday: local-llm-engine / -proxy each had 13 frozen, the message-channel sockets long gone); pitfall
#: docs/pitfalls/deploy/pm2-freezes-the-callers-env-into-the-app.md.
#: Matched by **substring** = the semantics of pm2 `filter_env` (pm2 7.1.0 `lib/Common.js::filterEnv`: `key.includes(token)`) => this table is exactly
#: the tail of each app's `filter_env` in `deploy/<host>/ecosystem.config.js` (locked by tests/test_deploy_files.py, reconciled by real node evaluation).
#: Names follow the dev harness's `lib/agentkit/childenv.py::PM2_FILTER_TOKENS` (that is the source of truth; this repo cannot import it -- when names are added there, add them here).
#: `HARNESS_AUTODEV_DISPATCH` (dispatch-session marker): over there it is `PM2_ONLY_EXACT` --
#:   stripped only at the pm2 boundary and kept for child claude processes (nested dispatch is blocked by it). Every consumer of this table **sits at the pm2 boundary** (`node_env` is only for invoking pm2,
#:   `unset_sh` runs before a manual pm2 invocation, the ecosystem `filter_env`), and this repo starts no claude children => listing it here equals "strip only the pm2 copy".
#:   Substring semantics also filter `HARNESS_AUTODEV_DISPATCH_DIR` (the harness's override key for its location, which likewise must not be frozen into long-running apps).
SESSION_ENV_TOKENS = ("CLAUDE_CONFIG_DIR", "CLAUDECODE", "AI_AGENT", "CLAUDE_EFFORT", "CLAUDE_PID", "CLAUDE_CODE",
                      "ANTHROPIC_API_KEY", "HARNESS_CLAUDE_API_LEG", "HARNESS_CLAUDE_API_SITE", "HARNESS_CLAUDE_API_SINCE",
                      "HARNESS_CLAUDE_API_KEYSHA", "HARNESS_AUTODEV_DISPATCH")


def is_session_key(name: str) -> bool:
    """Is this env name part of the Claude session family (pure; substring semantics, consistent with pm2 `filter_env` -- over-filter rather than leak)."""
    return any(t in str(name) for t in SESSION_ENV_TOKENS)


def session_keys(env: Optional[Mapping[str, str]]) -> List[str]:
    """Session-family key names in this env, sorted (pure; ⛔ names only, never values: they contain message-channel tokens)."""
    return sorted(str(k) for k in (env or {}) if is_session_key(str(k)))


def unset_sh(env: Optional[Mapping[str, str]]) -> str:
    """Shell side: the line that `unset`s every session-family key in `env` (for `eval`); none present -> `:` (no-op)."""
    keys = session_keys(env)
    return ("unset " + " ".join(shlex.quote(k) for k in keys)) if keys else ":"


def frozen_session_keys(proc: Mapping) -> List[str]:
    """Session-family key names frozen on one process in `pm2 jlist` (pure). **Looks in both places**: top-level `pm2_env` and `pm2_env.env` -- a pm2 restart with new code
    "merges without deleting", so looking only at `pm2_env.env` reports clean after `--update-env` while newly started children still get them (measured 2026-11-01)."""
    pe = proc.get("pm2_env") if isinstance(proc, Mapping) else None
    pe = pe if isinstance(pe, Mapping) else {}
    inner = pe.get("env") if isinstance(pe.get("env"), Mapping) else {}
    names = {str(k) for k, v in pe.items() if not isinstance(v, (Mapping, list))} | {str(k) for k in inner}
    return sorted(k for k in names if is_session_key(k))


def _ver(path: str):
    m = re.search(r"/v(\d+)\.(\d+)\.(\d+)/bin/", path)
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def find(name: str, *, home: Optional[str] = None) -> Optional[str]:
    p = shutil.which(name)
    if p:
        return p
    home = home or os.path.expanduser("~")
    local = os.path.join(home, ".local", "bin", name)
    if os.access(local, os.X_OK):
        return local
    cands = sorted(glob.glob(os.path.join(home, ".nvm/versions/node/*/bin/" + name)), key=_ver, reverse=True)
    return cands[0] if cands else None


def node_env(env: Optional[Mapping[str, str]] = None) -> dict:
    """An env that can actually run node scripts (pm2 / npm): prepends the bin directories of node and pm2 to PATH (adding only pm2's is not enough --
    `~/.local/bin/pm2` is a symlink to a `#!/usr/bin/env node` script and that directory has no node), removes pm2's IPC keys and the Claude session family
    (`SESSION_ENV_TOKENS`: the pm2 CLI merges the caller's env into any app it touches; `restart --update-env` / restart from an ecosystem file both bypass `filter_env`)."""
    src = os.environ if env is None else env
    out = {k: v for k, v in src.items() if k not in NODE_IPC_KEYS and not is_session_key(k)}
    dirs: List[str] = []
    for name in ("node", "pm2"):
        p = find(name)
        if p and os.path.dirname(p) not in dirs:
            dirs.append(os.path.dirname(p))
    cur = [x for x in (out.get("PATH") or "").split(os.pathsep) if x]
    out["PATH"] = os.pathsep.join([d for d in dirs if d not in cur] + cur)
    return out


def parse_jlist(stdout: str):
    """`pm2 jlist` stdout -> process list; unparsable -> None (⛔ not an empty list). With mismatched pm2 versions a banner is prepended to stdout
    (`>>>> In-memory PM2 is out-of-date`, `[PM2] …`) => parse the whole thing first, otherwise try at **every** `[` and take the first that really parses to a list."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, list) else None
    except ValueError:
        pass
    dec = json.JSONDecoder()
    i = text.find("[")
    while i != -1:
        try:
            data, _end = dec.raw_decode(text, i)
        except ValueError:
            data = None
        if isinstance(data, list):
            return data
        i = text.find("[", i + 1)
    return None
