# -*- coding: utf-8 -*-
"""local_llm.agent.pi.loop -- the **device-tier Pi tool loop**: one call = one bounded Pi session with a tool whitelist + directory sandbox + output limits + explicit failures
(replaces Gideon's own `qwen_tools.run_loop`). Design doc `docs/design/pi-loop.md`.

    from local_llm.agent.pi import loop as PL
    out = PL.run(client, prompt="Turn last week's to-dos in notes/ into a checklist in todo.md", tools=PL.TIERS["write"],
                 cwd="/data/me", add_dirs=["/data/shared"], limits=PL.Limits(tool_output_chars=8000, total_output_chars=48000),
                 priority="background", thinking="medium", deadline_s=600, max_requests=24, workdir="/state/run-1")
    out.ok / out.text / out.failure / out.why / out.calls

## Rules (all criteria live here and in `guard.py`)
- The whitelist `tools` is required on every call (no default, never empty): `TIERS` mirrors Gideon's read / write / device tiers; Pi's `--tools` enables only those and the guard checks again.
- Directory sandbox `cwd` + `add_dirs`: read tools may only read inside these directories, write tools may only write inside cwd; anything outside is blocked (the model gets an error result saying so);
  bash (device tier only) is not path-fenced -- criteria and rationale in the `guard.py` docstring.
- Output limits `limits` (both required): per tool result and the round total of tool results; once the total is reached no more tools run. The final answer's length is governed by Pi's configured output cap
  (`config.MAX_TOKENS`)。
- Bounded: wall clock `deadline_s` and request count `max_requests` (including Pi's automatic retries after preemption / errors) are both required. Priority `priority` is required (agent sessions are usually background).
- **Failures are explicit; answers are never made up** (`classify`): when `ok=False`, `text` is always `""` (even if Pi said something mid-way), `failure` is one of `FAILURES`,
  and `why` is one plain sentence. Note: Pi 1.4.0 exits with code 0 under `--mode json` even when the model errors, so success is judged by the last assistant message's stopReason
  (`session.FAILED_STOPS`; `length` = answer truncated -> `truncated`), never by the exit code alone. Guard misses (whitelisted tool calls Pi really executed whose
  toolCallId does not match what the guard asked + settled: the extension was not wired in) -> `guard_unavailable`, never passed off as a normal result. Upstream 4xx (the request itself is bad,
  including the engine's "… context preserved." context overflow) -> `rejected`, never reported as "service unavailable this time" (a retry would 4xx again). Decision order and when each class
  appears: the failure-class table in the design doc.
- `calls` has one row per block / per tool result `{name, ok, error, chars, kept, cut}` (no arguments or result bodies); a verdict the guard did not finish within its budget
  is booked as `guard_timeout` (consistent with the "block / withhold" the model saw; "Verdict budget" in the `guard.py` docstring).
- "Last upstream request" = the last one booked when the relay shut down, including in-flight ones cut at shutdown (booked as Pi disconnecting, not an upstream failure): a request still in flight when the wall clock runs out
  -> `deadline`; Pi stuck in a retry backoff after a failure (nothing in flight) -> the last one is that failure -> `model_unavailable`.
- `scrub` (optional) = the caller's scrub function: every tool result goes through it before reaching the model (if it raises, the result is withheld; see `guard.py`).
"""
from __future__ import annotations

import collections
import dataclasses
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence

from local_llm.agent.pi import guard as GD
from local_llm.agent.pi import install as PI
from local_llm.agent.pi import relay as RL
from local_llm.agent.pi import session as SE

Limits = GD.Limits
TIERS = GD.TIERS

FAIL_PI = "pi_unavailable"
FAIL_MODEL = "model_unavailable"
FAIL_REJECTED = "rejected"
FAIL_BUDGET = "request_budget"
FAIL_DEADLINE = "deadline"
FAIL_CANCELLED = "cancelled"
FAIL_PI_ERROR = "pi_error"
FAIL_EMPTY = "empty_answer"
FAIL_NO_TOOL = "no_tool_success"
FAIL_TRUNCATED = "truncated"
FAIL_GUARD = "guard_unavailable"
FAILURES = (FAIL_PI, FAIL_MODEL, FAIL_REJECTED, FAIL_BUDGET, FAIL_DEADLINE, FAIL_CANCELLED, FAIL_PI_ERROR, FAIL_EMPTY,
            FAIL_NO_TOOL, FAIL_TRUNCATED, FAIL_GUARD)


@dataclasses.dataclass
class Outcome:
    ok: bool
    text: str                     # final answer; always "" when ok=False
    failure: str                  # "" or one of FAILURES
    why: str                      # one plain sentence when ok=False (no key)
    stage: str                    # install / relay / run (where it stopped)
    calls: List[dict]             # guard ledger (no arguments / result bodies)
    used_chars: int               # total chars of tool results returned to the model this round
    stats: Dict[str, Any]         # Pi event-stream summary (turns, tool calls, auto retries, errors, usage)
    relay: Dict[str, Any]         # relay summary (request count, tokens, status of the last one)
    workdir: str                  # relay log / event stream / config all live here


#: Upstream answers meaning "service unavailable this time" (key unavailable / unreachable / queue full / engine restarting …); any other 4xx = the request itself is bad (a retry fails again).
UNAVAILABLE_STATUSES = (401, 403, 408, 429)


def _upstream_rejected(last: Dict[str, Any]) -> bool:
    """Whether the relay's last upstream request was rejected by upstream as a bad request (pure; a 4xx that is not in `UNAVAILABLE_STATUSES` and not a budget refusal)."""
    st = last.get("status") if last else None
    return isinstance(st, int) and 400 <= st < 500 and st not in UNAVAILABLE_STATUSES and not last.get("refused")


def _upstream_failed(last: Dict[str, Any]) -> bool:
    """Whether upstream failed to answer the relay's last request (pure): non-200 (including 401 for an unavailable key, 502 for unreachable), or 200 with an error (an error event in the stream:
    preempted / cut by the engine; stream broke before the end). Pi disconnecting itself (`relay.CLIENT_CLOSED`) does not count; budget refusals are judged separately (`refused`)."""
    if not last or last.get("refused"):
        return False
    if last.get("status") not in (200, None):
        return True
    err = str(last.get("error") or "")
    return bool(err) and not err.startswith(RL.CLIENT_CLOSED)


def _guard_missed(stats: Dict[str, Any], g: Dict[str, Any]) -> int:
    """How many whitelisted tool calls Pi really executed bypassed the guard (pure; 0 = none). Reconciled by toolCallId: executed ones (`EventStats.executed`,
    only those that really ran -- Pi also emits tool_execution_start for calls that failed argument validation / sit in truncated messages, yet never calls the hooks) must have been both asked (allowed) and settled
    (sent a tool_result). Never count tool_execution_start: one bad-argument call from the model would make a healthy round look like a broken guard."""
    executed = stats.get("executed")
    if not isinstance(executed, list):
        return 0
    tools = set(g.get("tools") or ())
    ran = collections.Counter(str(x[1]) for x in executed if isinstance(x, (list, tuple)) and len(x) == 2 and x[0] in tools)
    asked = collections.Counter(str(i) for i in g.get("asked_ids") or [])
    settled = collections.Counter(str(i) for i in g.get("settled_ids") or [])
    return sum(max(0, n - min(asked[k], settled[k])) for k, n in ran.items())


def classify(res: Dict[str, Any], *, require_tool_success: bool) -> tuple:
    """Result of `session.run_once` -> `(ok, failure, why)` (pure). Rules in the module docstring."""
    g = res.get("guard") or {}
    relay = res.get("relay") or {}
    last = relay.get("last") or {}
    stage = res.get("stage")
    if stage == "install":
        return False, FAIL_PI, str(res.get("why") or "Pi could not be installed")
    if stage == "relay":
        if res.get("relay_error") == "ValueError":
            return False, FAIL_REJECTED, str(res.get("why"))
        return False, FAIL_MODEL, "model unavailable this time (Pi not started): %s" % res.get("why")
    stats = res.get("stats") or {}
    if not res.get("ok"):
        why_killed = str(res.get("why_killed") or "")
        if why_killed.startswith("cancelled"):
            return False, FAIL_CANCELLED, why_killed
        if _upstream_rejected(last):
            return False, FAIL_REJECTED, ("upstream rejected this request (%s %s): the request itself is bad and a retry would fail the same way; \"context preserved\" = one round of tool results "
                                          "overflowed the context; lower the limits or split the task" % (last.get("status"), str(last.get("error") or "")[:200]))
        if _upstream_failed(last):
            return False, FAIL_MODEL, "model unavailable this time: upstream's last answer was %s %s (Pi: %s)" % (
                last.get("status"), str(last.get("error") or "")[:200], res.get("why") or "did not finish")
        if last.get("refused") == RL.REFUSE_WALLCLOCK or (why_killed and not last.get("refused")):
            return False, FAIL_DEADLINE, "wall clock ran out (deadline_s) before Pi finished: %s" % (why_killed or last.get("refused"))
        if last.get("refused") or (relay.get("totals") or {}).get("refused"):
            return False, FAIL_BUDGET, "request budget used up (max_requests, including auto retries) before Pi finished: %s" % (res.get("why") or "")
        return False, FAIL_PI_ERROR, str(res.get("why") or "Pi did not finish properly")
    missed = _guard_missed(stats, g)
    if missed:
        return False, FAIL_GUARD, ("%d tool call(s) that really executed bypassed the guard (extension not wired in / verdict not returned); this round's fence and limits cannot be verified; "
                                   "see the event stream and relay log in the workdir" % missed)
    if stats.get("last_stop") == "length":
        return False, FAIL_TRUNCATED, ("the last answer hit the output cap (%d tokens) and was truncated; a partial answer is never returned; split the task and ask again"
                                       % RL.MAX_TOKENS)
    if not str(res.get("final_text") or "").strip():
        return False, FAIL_EMPTY, "Pi finished normally but the last answer is empty (an empty answer is never returned)"
    if require_tool_success and not g.get("succeeded"):
        return False, FAIL_NO_TOOL, ("answered without a single successful tool use despite having tools (blocked %d times, withheld %d times for caller scrub errors, guard verdict timed out %d times)"
                                     % (int(g.get("blocked") or 0), int(g.get("scrub_failed") or 0),
                                        int(g.get("timed_out") or 0)))
    return True, "", ""


def run(client, *, prompt: str, tools: Sequence[str], cwd: str, limits: GD.Limits, priority: str, thinking: str,
        deadline_s: float, max_requests: int, workdir: str, add_dirs: Sequence[str] = (),
        require_tool_success: bool = False, scrub: Optional[Callable[[str], str]] = None, system_prompt_file: str = "",
        cancel: Optional[threading.Event] = None,
        ensure: Callable[..., Dict[str, Any]] = PI.ensure, log: Callable[[str], None] = lambda s: None) -> Outcome:
    """See the module docstring. Bad arguments -> ValueError (no request sent, Pi not started); everything else comes back as an `Outcome`, never raised."""
    policy = GD.make_policy(tools=tools, cwd=cwd, add_dirs=add_dirs, limits=limits)
    if not isinstance(thinking, str) or not thinking:
        raise ValueError("thinking is required: off or a level the server accepts (valid levels are checked against server capabilities when the relay starts)")
    guard = GD.Guard(policy, scrub=scrub)
    try:
        res = SE.run_once(client, prompt=prompt, cwd=policy.cwd, priority=priority, thinking=thinking, workdir=workdir,
                          deadline_s=deadline_s, max_requests=max_requests, system_prompt_file=system_prompt_file,
                          cancel=cancel, ensure=ensure, log=log, guard=guard)
    except OSError as e:                          # cannot create the workdir / write the config: report it, never raise
        return Outcome(ok=False, text="", failure=FAIL_PI_ERROR, why="cannot write the workdir: %s: %s" % (type(e).__name__, e),
                       stage="", calls=[], used_chars=0, stats={}, relay={}, workdir=workdir)
    ok, failure, why = classify(res, require_tool_success=require_tool_success)
    g = res.get("guard") or guard.summary()
    return Outcome(ok=ok, text=str(res.get("final_text") or "").strip() if ok else "", failure=failure, why=why,
                   stage=str(res.get("stage") or ""), calls=list(g.get("calls") or []),
                   used_chars=int(g.get("used_chars") or 0), stats=dict(res.get("stats") or {}),
                   relay=dict(res.get("relay") or {}), workdir=workdir)
