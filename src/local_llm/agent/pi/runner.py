# -*- coding: utf-8 -*-
"""local_llm.agent.pi.runner -- build Pi's argv / env, run one session and supervise it (pure functions + one process watchdog).

- Isolation: `--no-session` + no auto-discovery of extensions / skills / prompts / context files / agents (`-ne -ns -np -nc -na`) + `--no-mcp` + `--offline`
  -- this round only consumes what the caller explicitly provides (extensions `-e`, tool whitelist `--tools`, system prompt file).
- Tools: `tools=None` = Pi's built-in set (read / bash / edit / write …, needed for multi-step read / write / run commands); a list = only those
  (an empty list is not allowed: Pi treats "empty" as "everything"; to disable all built-ins, list only the extension's tool names).
- env: strip `ANTHROPIC_*` / `OPENAI_*` / `CLAUDE_CODE_*` / `CLAUDE_CONFIG_DIR` (this round only talks to the local relay; nothing may leak to cloud models),
  `PI_CODING_AGENT_DIR` = this round's config dir, telemetry / version checks off; add loopback to `NO_PROXY` / `no_proxy` (Pi's fetch honours HTTP(S)_PROXY;
  without it, requests to the local relay -- token included -- would detour through the proxy); `JITI_FS_CACHE=false` (extensions are transpiled fresh each time, never from a world-writable cache in tmpdir),
  `NODE_DISABLE_COMPILE_CACHE=1` (Pi's entry point `enableCompileCache()` puts node's compile cache in `os.tmpdir()` by default; disabling it costs only tens of ms);
  with `tmpdir`, point `TMPDIR` / `TMP` / `TEMP` there (`os.tmpdir()` honours them; Pi writes the full text of over-long bash output there -- session passes a private one and deletes it afterwards).
- A prompt starting with `@` / `-` gets a leading space (`safe_prompt`): Pi treats an `@x` positional argument as "read file x into the first message" (bypassing every tool hook)
  and `-x` as an option; `--` does not help (an `@x` after it is still a file, and it also turns on project trust).
- Event stream: each line is cut to 20000 chars before hitting disk; the last assistant message's body / stopReason are kept in memory (`EventStats.final_text` / `last_stop`);
  never read them back from the clipped file (a long answer's line fails to parse and falls back to the previous message).
- Shutdown (first wins): Pi finishes by itself / the caller says stop (`should_stop`, with `STOP_GRACE_S` for it to exit on its own) / wall clock `deadline` / external cancel (`cancel`).
  Stopping = TERM -> KILL the whole process group (no child of Pi survives). `cancel` already set **before** Pi starts -> Pi is not started (never start then kill).
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from local_llm._internal import proctree
from local_llm.agent.pi import config as PC

#: Seconds Pi gets to exit on its own after the caller says stop.
STOP_GRACE_S = 8
#: Event types not written to disk (streaming deltas: large volume, no signal).
NOISY_EVENTS = ("message_update", "tool_execution_update")
#: Prefixes / keys stripped from the child's env (this round only talks to the local relay).
STRIP_ENV_PREFIXES = ("ANTHROPIC_", "OPENAI_", "CLAUDE_CODE_")
STRIP_ENV_KEYS = ("CLAUDE_CONFIG_DIR",)
#: Hosts that must be reached directly (added to NO_PROXY / no_proxy).
NO_PROXY_HOSTS = ("127.0.0.1", "localhost")
#: Envs node's `os.tmpdir()` checks in order (with `tmpdir`, all three point there).
TMPDIR_KEYS = ("TMPDIR", "TMP", "TEMP")


def safe_prompt(prompt: str) -> str:
    """Positional prompt argument (pure): prefix a space when it starts with `@` / `-` (see the module docstring)."""
    return " " + prompt if prompt[:1] in ("@", "-") else prompt


def assistant_text(message: Any) -> str:
    """Body of one Pi assistant message (pure; content is a string, or the texts of `[{type: text, text}]` joined; thinking blocks excluded)."""
    parts = message.get("content") if isinstance(message, dict) else None
    if isinstance(parts, str):
        return parts
    if isinstance(parts, list):
        return "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text")
    return ""


def argv(*, node: str, cli: str, model_id: str, thinking: str, prompt: str, system_prompt_file: str = "",
         extensions: Sequence[str] = (), tools: Optional[Sequence[str]] = None) -> List[str]:
    """Pi argv for one session (pure). See the module docstring."""
    if tools is not None and not list(tools):
        raise ValueError("tools, when given, must not be an empty list (Pi treats empty as everything); pass None for Pi's built-in tools")
    out = [node, cli, "--mode", "json", "--no-session", "-ne"]
    for e in extensions:
        out += ["-e", e]
    out += ["--no-mcp", "-ns", "-np", "-nc", "-na", "--offline"]
    if tools is not None:
        out += ["--tools", ",".join(tools)]
    out += ["--model", "%s/%s" % (PC.PROVIDER, model_id), "--thinking", thinking]
    if system_prompt_file:
        out += ["--system-prompt", system_prompt_file]
    return out + [safe_prompt(prompt)]


def env_for(*, agent_dir: str, node: str, token_env: str, token: str, extra: Optional[Mapping[str, str]] = None,
            base: Optional[Mapping[str, str]] = None, tmpdir: str = "") -> Dict[str, str]:
    """Pi's env for this round (pure; rules in the module docstring). Empty `tmpdir` = leave the caller's temp dir alone."""
    e = dict(os.environ if base is None else base)
    for k in list(e):
        if k.startswith(STRIP_ENV_PREFIXES) or k in STRIP_ENV_KEYS:
            e.pop(k, None)
    e.update({"PI_CODING_AGENT_DIR": agent_dir, "PI_OFFLINE": "1", "PI_TELEMETRY": "0", "PI_SKIP_VERSION_CHECK": "1",
              "JITI_FS_CACHE": "false", "NODE_DISABLE_COMPILE_CACHE": "1", token_env: token,
              "PATH": os.path.dirname(node) + os.pathsep + e.get("PATH", "")})
    if tmpdir:
        e.update({k: tmpdir for k in TMPDIR_KEYS})
    have = [h.strip() for k in ("NO_PROXY", "no_proxy") for h in str(e.get(k) or "").split(",") if h.strip()]
    merged = ",".join(dict.fromkeys(have + list(NO_PROXY_HOSTS)))     # merge both into one and write it back (when only one was set, never overwrite it with the other)
    e["NO_PROXY"] = e["no_proxy"] = merged
    e.update(dict(extra or {}))
    return e


class EventStats:
    """Summary of Pi's `--mode json` event stream (pure data processing; `feed` it line by line)."""

    def __init__(self) -> None:
        self.turns = 0
        self.tool_calls: List[str] = []
        self.executed: List[List[str]] = []      # tool calls that really executed [name, toolCallId] (tool_execution_end carrying durationMs)
        self.retries = 0
        self.compactions = 0
        self.errors: List[str] = []
        self.last_stop = ""
        self.final_text = ""               # body of the last assistant message (kept in memory, not from the clipped file)
        self.settled = False
        self.aborted = False
        self.usage = {"input": 0, "output": 0}

    def feed(self, ev: Dict[str, Any]) -> None:
        t = ev.get("type")
        if t == "turn_start":
            self.turns += 1
        elif t == "tool_execution_start":
            self.tool_calls.append(str(ev.get("toolName") or ""))
        elif t == "tool_execution_end" and "durationMs" in ev:
            # Pi 1.4.0 only sets durationMs for calls that really ran execute; unregistered / failed validation / blocked by an extension / calls in truncated messages have none
            self.executed.append([str(ev.get("toolName") or ""), str(ev.get("toolCallId") or "")])
        elif t == "auto_retry_start":
            self.retries += 1
        elif t == "auto_retry_end" and not ev.get("success"):
            self.errors.append("retries exhausted: %s" % str(ev.get("finalError") or "")[:300])
        elif t == "compaction_start":
            self.compactions += 1
        elif t == "message_end":
            m = ev.get("message") or {}
            if m.get("role") == "assistant":
                self.last_stop = str(m.get("stopReason") or "")
                self.final_text = assistant_text(m).strip()
                if m.get("errorMessage"):
                    self.errors.append(str(m.get("errorMessage"))[:400])
                u = m.get("usage") or {}
                for k in ("input", "output"):
                    if isinstance(u.get(k), int):
                        self.usage[k] += u[k]
        elif t == "agent_settled":
            self.settled = True
            self.aborted = bool(ev.get("aborted"))
        elif t == "extension_error":
            self.errors.append("extension: %s" % str(ev.get("error") or "")[:300])

    def summary(self) -> Dict[str, Any]:
        return {"turns": self.turns, "tool_calls": len(self.tool_calls), "tool_names": list(self.tool_calls),
                "executed": [list(x) for x in self.executed],
                "retries": self.retries, "compactions": self.compactions, "errors": self.errors[-5:],
                "last_stop": self.last_stop, "settled": self.settled, "aborted": self.aborted, "usage": dict(self.usage)}


def run(cmd: List[str], *, env: Dict[str, str], cwd: str, events_path: str, deadline: float,
        should_stop: Callable[[], bool], cancel: threading.Event) -> Dict[str, Any]:
    """Run one Pi session and supervise it -> `{"rc","killed","why_killed","started","stats","stderr_tail","duration_s"}` (shutdown rules in the module docstring)."""
    t0 = time.time()
    stats = EventStats()
    if cancel.is_set():
        return {"rc": None, "killed": False, "why_killed": "cancelled before start", "started": False,
                "stats": stats.summary(), "stderr_tail": "", "duration_s": 0.0}
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        return {"rc": 127, "killed": False, "why_killed": "", "started": False, "stats": stats.summary(),
                "stderr_tail": "cannot start Pi: %s" % exc, "duration_s": 0.0}
    err_buf: List[bytes] = []

    def pump_out() -> None:
        with open(events_path, "a", encoding="utf-8") as fh:
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    fh.write(json.dumps({"type": "raw", "line": line[:500]}) + "\n")
                    continue
                if isinstance(ev, dict):
                    stats.feed(ev)
                    if ev.get("type") not in NOISY_EVENTS:
                        fh.write(json.dumps(ev, ensure_ascii=False)[:20000] + "\n")

    def pump_err() -> None:
        for raw in iter(p.stderr.readline, b""):
            err_buf.append(raw)
            if len(err_buf) > 400:
                del err_buf[:100]
    th = [threading.Thread(target=pump_out, daemon=True), threading.Thread(target=pump_err, daemon=True)]
    for x in th:
        x.start()
    killed, why = False, ""
    stop_seen: Optional[float] = None
    while p.poll() is None:
        now = time.time()
        if cancel.is_set():
            killed, why = True, "cancelled"
        elif now >= deadline:
            killed, why = True, "wall-clock budget exhausted"
        elif should_stop():
            stop_seen = stop_seen or now
            if now - stop_seen >= STOP_GRACE_S:
                killed, why = True, "caller asked it to stop"
        if killed:
            proctree.killtree(p.pid)
            break
        time.sleep(0.5)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proctree.killtree(p.pid, grace_s=0)
    for x in th:
        x.join(timeout=5)
    return {"rc": p.returncode, "killed": killed, "why_killed": why, "started": True, "stats": stats.summary(),
            "final_text": stats.final_text, "stderr_tail": b"".join(err_buf).decode("utf-8", "replace")[-2000:],
            "duration_s": round(time.time() - t0, 1)}
