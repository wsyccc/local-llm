# -*- coding: utf-8 -*-
"""local_llm.agent.pi.session -- end-to-end "have the local model do a multi-step task with Pi" (the code version of the recipe in `docs/design/agent.md` section 4.5;
CLI `local-llm pi run`): install the pinned Pi -> start the local relay -> write this round's config -> run Pi -> shut the relay down -> return the result.

- The thinking level is chosen by **task kind** (`KIND_THINKING`; data = experiment E2, agent.md section 3.2): short Q&A / information extraction / short post-screenshot tasks
  = off; changing code / fixing bugs / troubleshooting = `medium` (low is actually slower than medium; high / minimal make the engine 500). The table gives a **suggested level**; the final one must be
  in the server capability `thinking.efforts` (or off) -- if the server does not accept it, that is an error; never switch levels silently. An explicit `thinking` from the caller wins.
- Priority (`priority`) is required, no default: agent sessions usually use background (serve.md section 4.1).
- Bounded: wall clock `deadline_s` and request count `max_requests` are both required (the relay refuses by request count, the watchdog kills the whole process group by wall clock).
- `final_text` in the result = the body of Pi's last assistant message (recorded in memory by the watchdog while reading the event stream, `runner.EventStats.final_text`; never read back from the
  file on disk -- each line there is cut to 20000 chars, so a long answer's line fails to parse and falls back to the previous message); relay log / event stream / config all live in `workdir`, with no key.
- `ok` = Pi finished normally: exit code 0, not killed, the event stream has an end, **and** the last assistant message's stopReason is not `error` / `aborted`
  (Pi 1.4.0 under `--mode json` exits 0 with an end event even when the model errors; looking only at the exit code would count failures as success).
- With `guard` (a `guard.Guard`, used by the device-tier tool loop `loop.run`): the relay opens the guard endpoint, loads this package's guard extension (`guard.EXTENSION_PATH`),
  passes the guard URL / timeout per "Extension env protocol" in the `guard.py` docstring, and writes the guard token to a 0600 file in the workdir (`GUARD_TOKEN_FILE`; the extension deletes it after reading,
  and this module deletes it at cleanup if still present); tool whitelist = `guard.policy.tools`, and `cwd` must be the fence's cwd (mismatch = programming error).
  The result gets an extra `guard` item (`Guard.summary()`); when it stops at relay start, `relay_error` = the exception class name (`ValueError` = priority / thinking level not accepted by the server).
- Pi's temp directory is private to this round (`tempfile.mkdtemp`, 0700; `runner.env_for(tmpdir=…)`) and deleted afterwards: Pi writes the **full** text of over-long bash output
  (unclipped, unscrubbed) into `os.tmpdir()`, which must not stay in a shared place that outlives the run.
- Shutdown calls `relay.close()` first (cuts and books requests still waiting on upstream when Pi was stopped), then takes `relay.summary()` (never before: the last one would not be booked yet).
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional, Sequence

from local_llm._internal.atomicio import write_text_atomic
from local_llm.agent.pi import config as PC
from local_llm.agent.pi import guard as GD
from local_llm.agent.pi import install as PI
from local_llm.agent.pi import relay as RL
from local_llm.agent.pi import runner as RN

OFF = RL.THINKING_OFF
#: Task kind -> suggested thinking level (see the module docstring).
KIND_THINKING: Dict[str, str] = {"qa": OFF, "extract": OFF, "screenshot": OFF,
                                 "code": "medium", "fix": "medium", "debug": "medium"}
#: The relay's one-time token for Pi is passed in this env (Pi's models.json only names the env).
TOKEN_ENV = "LOCAL_LLM_RELAY_TOKEN"
#: These stopReasons on the last assistant message = this round failed (Pi 1.4.0 values).
FAILED_STOPS = ("error", "aborted")
#: Names of the files in the workdir.
AGENT_DIR, RELAY_LOG, EVENTS = "pi", "relay.jsonl", "pi-events.jsonl"
#: Hand-off file for the guard token (0600; the extension reads and deletes it on load).
GUARD_TOKEN_FILE = ".guard-token"
#: Prefix of Pi's private temp directory name.
TMP_PREFIX = "local-llm-pi-"


def thinking_for(kind: str, efforts: Sequence[str]) -> str:
    """Task kind -> this round's thinking level (pure). Unknown kind / level the server does not accept -> ValueError (never substitute another)."""
    if kind not in KIND_THINKING:
        raise ValueError("task kind must be one of %s, got %r" % (" / ".join(sorted(KIND_THINKING)), kind))
    want = KIND_THINKING[kind]
    if want != OFF and want not in tuple(efforts):
        raise ValueError("task kind %s needs thinking level %s, but the server only accepts %s" % (kind, want, " / ".join(efforts) or "(thinking not supported)"))
    return want


def last_assistant_text(events_path: str) -> str:
    """Body of the **last** assistant message in this round's event stream (reads the file only; unreadable / none -> "")."""
    text = ""
    try:
        with open(events_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or ev.get("type") != "message_end":
                    continue
                m = ev.get("message") or {}
                if m.get("role") != "assistant":
                    continue
                text = RN.assistant_text(m)
    except OSError:
        return ""
    return text.strip()


def run_once(client, *, prompt: str, cwd: str, priority: str, thinking: str, workdir: str, deadline_s: float,
             max_requests: int, tools: Optional[Sequence[str]] = None, extensions: Sequence[str] = (),
             system_prompt_file: str = "", cancel: Optional[threading.Event] = None,
             ensure: Callable[..., Dict[str, Any]] = PI.ensure,
             log: Callable[[str], None] = lambda s: None, guard: Optional[GD.Guard] = None) -> Dict[str, Any]:
    """Run one -> `{ok, stage, why, rc, why_killed, final_text, stats, relay, workdir}` (plus `guard` when a guard is given). `stage` = where it stopped
    (`install` / `relay` / `run`); `ok` = Pi itself finished normally (rc 0, not killed, end event in the stream). Never raises (except programming errors)."""
    if not prompt.strip():
        raise ValueError("prompt must not be empty")
    if deadline_s <= 0 or max_requests <= 0:
        raise ValueError("deadline_s / max_requests must both be positive (bounded, no defaults)")
    env_extra: Dict[str, str] = {}
    if guard is not None:
        if tools is not None and tuple(tools) != guard.policy.tools:
            raise ValueError("with guard, do not also pass tools (there is only one whitelist: guard.policy.tools)")
        if os.path.realpath(cwd) != guard.policy.cwd:
            raise ValueError("cwd must be the fence's cwd (%s), got %s" % (guard.policy.cwd, cwd))
        tools = guard.policy.tools
        extensions = tuple(extensions) + (GD.EXTENSION_PATH,)
    os.makedirs(workdir, exist_ok=True)
    out: Dict[str, Any] = {"ok": False, "stage": "install", "why": "", "rc": None, "why_killed": "", "final_text": "",
                           "stats": {}, "relay": {}, "workdir": workdir}
    if guard is not None:
        out["guard"] = guard.summary()
    pi = ensure(log=log)
    if not pi.get("ok"):
        out["why"] = "Pi could not be installed: %s" % pi.get("why")
        return out
    out["stage"] = "relay"
    relay = RL.Relay(client, thinking=thinking, priority=priority, log_path=os.path.join(workdir, RELAY_LOG), guard=guard)
    try:
        relay.start()
    except Exception as e:  # noqa: BLE001 -- proxy unreachable / capabilities unavailable / level not accepted: report as is
        relay.close()
        out["why"] = "relay failed to start: %s: %s" % (type(e).__name__, str(e)[:300])
        out["relay_error"] = type(e).__name__
        return out
    out["stage"] = "run"
    token_file = os.path.join(workdir, GUARD_TOKEN_FILE)
    tmpdir = ""
    try:
        if guard is not None:
            write_text_atomic(token_file, relay.guard_token, mode=0o600)
            env_extra = {GD.URL_ENV: relay.guard_url, GD.TOKEN_FILE_ENV: token_file,
                         GD.TIMEOUT_ENV: str(int(GD.EXT_TIMEOUT_S * 1000))}
        tmpdir = tempfile.mkdtemp(prefix=TMP_PREFIX)
        agent_dir = os.path.join(workdir, AGENT_DIR)
        PC.write_config(agent_dir, relay_base_url=relay.base_url, token_env=TOKEN_ENV, caps=relay.caps)
        cmd = RN.argv(node=pi["node"], cli=pi["cli"], model_id=relay.caps.model_id, thinking=thinking, prompt=prompt,
                      system_prompt_file=system_prompt_file, extensions=extensions, tools=tools)
        env = RN.env_for(agent_dir=agent_dir, node=pi["node"], token_env=TOKEN_ENV, token=relay.token, extra=env_extra,
                         tmpdir=tmpdir)
        deadline = time.time() + float(deadline_s)
        relay.begin_case("run", max_requests=int(max_requests), deadline=deadline)
        events = os.path.join(workdir, EVENTS)
        res = RN.run(cmd, env=env, cwd=cwd, events_path=events, deadline=deadline, should_stop=lambda: False,
                     cancel=cancel or threading.Event())
    finally:
        relay.close()                                # cut and book the in-flight request first, then take the summary
        out["relay"] = relay.summary()
        if guard is not None:
            out["guard"] = guard.summary()
            try:
                os.unlink(token_file)                # normally already deleted when the extension loaded; if not (extension did not start), delete it here
            except OSError:
                pass
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    stats = res.get("stats") or {}
    out.update(rc=res.get("rc"), why_killed=res.get("why_killed") or "", stats=stats,
               final_text=str(res["final_text"]) if "final_text" in res else last_assistant_text(events))
    out["ok"] = (res.get("rc") == 0 and not res.get("killed") and bool(stats.get("settled")) and not stats.get("aborted")
                 and stats.get("last_stop") not in FAILED_STOPS)
    if not out["ok"]:
        err_tail = " ".join(str(res.get("stderr_tail") or "").split())[-300:]      # when it fails to start (extension failed to load, etc.) the reason is only in stderr
        out["why"] = (out["why_killed"] or "; ".join(stats.get("errors") or [])
                      or ("Pi exit code %s%s" % (res.get("rc"), (": " + err_tail) if err_tail else "")))
    return out
