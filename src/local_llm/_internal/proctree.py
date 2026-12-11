# -*- coding: utf-8 -*-
"""Run a child process and **reap its whole process tree** (new session + killpg; bounded + cancellable).

Why: npm / node spawn further children; killing only the direct child leaves orphans. Start in a new session (`start_new_session`) and on cleanup send the whole process group
TERM -> wait a bit -> KILL. ⛔ Never kill by process name (it would hit other people's processes with the same name).
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from typing import Dict, List, Optional, Sequence

#: How long to wait after TERM before KILL (seconds).
TERM_GRACE_S = 3.0
TAIL_CHARS = 4000


def killtree(pid: int, *, grace_s: float = TERM_GRACE_S) -> str:
    """TERM the whole process group -> wait -> KILL if still alive. -> "term" / "kill" / "gone"."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return "gone"
    t_end = time.monotonic() + grace_s
    while time.monotonic() < t_end:
        try:
            os.killpg(pid, 0)
        except OSError:
            return "term"
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        return "term"
    return "kill"


def run(argv: Sequence[str], *, cwd: str, env: Optional[Dict[str, str]] = None, timeout_s: float,
        cancel: Optional[threading.Event] = None) -> Dict[str, object]:
    """-> `{rc, started, timed_out, cancelled, cleanup, out_tail, err_tail}`. `cancel` set -> reap the whole tree, `cancelled=True`.
    `cancel` already set before starting -> not started (`started=False`)."""
    out: Dict[str, object] = {"rc": None, "started": False, "timed_out": False, "cancelled": False, "cleanup": "",
                              "out_tail": "", "err_tail": ""}
    if cancel is not None and cancel.is_set():
        out["cancelled"] = True
        return out
    try:
        p = subprocess.Popen(list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        out["rc"], out["err_tail"] = 127, "%s: %s" % (type(e).__name__, e)
        return out
    out["started"] = True
    bufs: Dict[str, List[bytes]] = {"out": [], "err": []}

    def pump(stream, key):
        for chunk in iter(lambda: stream.read(4096), b""):
            bufs[key].append(chunk)
            if sum(len(c) for c in bufs[key]) > TAIL_CHARS * 4:
                bufs[key][:] = [b"".join(bufs[key])[-TAIL_CHARS * 2:]]
    th = [threading.Thread(target=pump, args=(p.stdout, "out"), daemon=True),
          threading.Thread(target=pump, args=(p.stderr, "err"), daemon=True)]
    for t in th:
        t.start()
    t_end = time.monotonic() + float(timeout_s)
    while p.poll() is None:
        if cancel is not None and cancel.is_set():
            out["cancelled"], out["cleanup"] = True, killtree(p.pid)
            break
        if time.monotonic() >= t_end:
            out["timed_out"], out["cleanup"] = True, killtree(p.pid)
            break
        time.sleep(0.2)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        out["cleanup"] = killtree(p.pid, grace_s=0)
        p.wait(timeout=10)
    for t in th:
        t.join(timeout=5)
    out["rc"] = p.returncode
    out["out_tail"] = b"".join(bufs["out"]).decode("utf-8", "replace")[-TAIL_CHARS:]
    out["err_tail"] = b"".join(bufs["err"]).decode("utf-8", "replace")[-TAIL_CHARS:]
    return out
