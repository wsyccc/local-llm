# -*- coding: utf-8 -*-
"""local_llm.agent.pi.install -- install the pinned Pi (`PI_PACKAGE@PI_VERSION`) into a per-user directory; if missing, **self-heal once** (npm, flock against concurrent installs).

Installs into `pi_home()` (default `~/.local/share/local_llm/pi/<version>`; callers may pass `home` explicitly, the env `HOME_ENV` also overrides) -- never a global install, never touches PATH.
Install failure = npm's error returned to the caller as is (never silently switch to another client / a cloud model). Cancel points: while waiting for the lock, before starting npm, and while npm runs, `cancel` is checked
(npm runs via `_internal.proctree.run`, which reaps its whole process tree when set).
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import time
from typing import Any, Callable, Dict, Optional

from local_llm._internal import nodebin, proctree

PI_PACKAGE = "@earendil-works/pi-coding-agent"
PI_VERSION = "1.4.0"
HOME_ENV = "LOCAL_LLM_PI_HOME"
INSTALL_TIMEOUT_S = 900
#: Max time to wait for an install lock held by another process (seconds): another process installing = wait for it to finish (install cap + margin), never wait forever.
LOCK_WAIT_S = INSTALL_TIMEOUT_S + 120
LOCK_POLL_S = 1.0


def pi_home(env: Optional[Dict[str, str]] = None) -> str:
    e = os.environ if env is None else env
    return os.path.expanduser(e.get(HOME_ENV) or os.path.join("~", ".local", "share", "local_llm", "pi", PI_VERSION))


def cli_path(home: str) -> str:
    return os.path.join(home, "node_modules", "@earendil-works", "pi-coding-agent", "dist", "bundle", "cli.js")


def version_of(home: str) -> str:
    try:
        with open(os.path.join(home, "node_modules", "@earendil-works", "pi-coding-agent", "package.json"),
                  encoding="utf-8") as fh:
            return str(json.load(fh).get("version") or "")
    except (OSError, ValueError):
        return ""


def lock_with_cancel(fd, *, wait_s: float, cancel=None, poll_s: float = LOCK_POLL_S) -> str:
    """Non-blocking polling for an exclusive flock -> "ok" / "cancelled" / "timeout". Never use a blocking LOCK_EX: if another process's install hangs, a cancel signal could not stop it."""
    t_end = time.monotonic() + max(0.0, wait_s)
    while True:
        if cancel is not None and cancel.is_set():
            return "cancelled"
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "ok"
        except OSError:
            pass
        if time.monotonic() >= t_end:
            return "timeout"
        if cancel is not None:
            cancel.wait(poll_s)
        else:
            time.sleep(poll_s)


def usable(home: str, node: str, cli: str) -> bool:
    """Installed and usable: right version + `node cli --version` really prints that version (a half-finished install has package.json but does not start)."""
    if version_of(home) != PI_VERSION or not os.path.isfile(cli):
        return False
    try:
        p = subprocess.run([node, cli, "--version"], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, PI_OFFLINE="1", PI_TELEMETRY="0"),
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and PI_VERSION in ((p.stdout or "") + (p.stderr or ""))


#: Legacy alias (used by tests / early callers).
_lock_with_cancel = lock_with_cancel


def ensure(*, home: str = "", log: Callable[[str], None] = lambda s: None, env: Optional[Dict[str, str]] = None,
           cancel=None, node: str = "", runner: Optional[Callable[..., Dict[str, Any]]] = None,
           lock_wait_s: Optional[float] = None) -> Dict[str, Any]:
    """Ensure the pinned Pi is present -> `{"ok","cli","node","home","version","installed_now","why","cancelled"}`. Installs once if missing (bounded, flock).
    `node` = a node the caller already found (default `_internal.nodebin.find`); `runner(argv, *, cwd, env, timeout_s, cancel) -> dict`
    = the npm call (default `_internal.proctree.run`); `lock_wait_s` = max wait for someone else's install lock (default `LOCK_WAIT_S`); callers with their own process-tree reaping inject it, returning a dict of the same shape:
    `rc / started / timed_out / cancelled / cleanup / out_tail / err_tail`)。"""
    home = home or pi_home(env)
    node = node or nodebin.find("node") or ""
    if not node:
        return {"ok": False, "why": "node not found (not on PATH / ~/.local/bin / nvm) -- Pi cannot run"}
    out: Dict[str, Any] = {"cli": cli_path(home), "node": node, "home": home, "installed_now": False, "cancelled": False}
    if usable(home, node, out["cli"]):
        return dict(out, ok=True, version=PI_VERSION, why="")
    os.makedirs(home, exist_ok=True)
    lock = open(os.path.join(home, ".install.lock"), "w")
    got = ""
    try:
        wait_s = LOCK_WAIT_S if lock_wait_s is None else float(lock_wait_s)
        got = lock_with_cancel(lock, wait_s=wait_s, cancel=cancel)
        if got == "cancelled":
            return dict(out, ok=False, cancelled=True, why="cancelled: still waiting for the Pi install lock (another process is installing); install not started")
        if got == "timeout":
            return dict(out, ok=False, why="waited more than %ss for another process to install Pi (lock %s)" % (wait_s, lock.name))
        if usable(home, node, out["cli"]):
            return dict(out, ok=True, version=PI_VERSION, why="")
        shutil.rmtree(os.path.join(home, "node_modules"), ignore_errors=True)   # clear leftovers of an interrupted install first
        npm = os.path.join(os.path.dirname(node), "npm")
        log("[local_llm.pi] installing %s@%s -> %s (self-heal once)" % (PI_PACKAGE, PI_VERSION, home))
        penv = dict(os.environ, PATH=os.path.dirname(node) + os.pathsep + os.environ.get("PATH", ""))
        r = (runner or proctree.run)([npm, "install", "--prefix", home, "--no-audit", "--no-fund", "--loglevel=error",
                          "%s@%s" % (PI_PACKAGE, PI_VERSION)], cwd=home, env=penv, timeout_s=INSTALL_TIMEOUT_S,
                         cancel=cancel)
        tail = ((r.get("err_tail") or "") + (r.get("out_tail") or ""))
        if r.get("cancelled"):
            return dict(out, ok=False, cancelled=True, cleanup=r.get("cleanup"),
                        why="cancelled: npm install %s" % ("killed mid-run" if r.get("started") else "not started"))
        if r.get("timed_out"):
            return dict(out, ok=False, cleanup=r.get("cleanup"), why="npm install timed out after %ss: %s" % (INSTALL_TIMEOUT_S,
                                                                                               tail[-400:]))
        if r.get("rc") != 0 or not usable(home, node, out["cli"]):
            return dict(out, ok=False, why="npm install %s@%s failed rc=%s: %s" % (PI_PACKAGE, PI_VERSION, r.get("rc"),
                                                                              tail[-800:]))
        return dict(out, ok=True, version=PI_VERSION, installed_now=True, why="")
    finally:
        try:
            if got == "ok":
                fcntl.flock(lock, fcntl.LOCK_UN)
        finally:
            lock.close()
