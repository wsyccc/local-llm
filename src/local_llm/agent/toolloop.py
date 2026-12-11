# -*- coding: utf-8 -*-
"""local_llm.agent.toolloop -- a **simple tool loop** over Python-function tools (no Pi).

    def get_weather(city: str) -> str: ...
    tools = [Tool("get_weather", "Get the weather for a city", {"type": "object", "properties": {"city": {"type": "string"}},
                                                "required": ["city"]}, get_weather)]
    out = run(client, [{"role": "user", "content": "Is it cold in Oslo today?"}], tools, purpose="me.weather", max_tokens=800,
              budget_s=120, priority="interactive", max_steps=4)
    out.result.text / out.stop_reason / out.calls

## Rules (all criteria live here)
- Each step = one `client.chat(..., tools=…)`; if the answer has `tool_calls` -> call each matching Python function (arguments parsed as JSON), feed the result back as
  a `role: tool` message and ask for the next step; no `tool_calls` -> done (`stop_reason` of that step).
- **Bounded**: at most `max_steps` steps (still wanting tools at the end -> `stop_reason = "max_steps"`); all steps share one `budget_s` (remaining < one minimal attempt -> stop ->
  `stop_reason = "timeout"`).
- Tool raises / arguments unparsable / model calls a nonexistent tool -> the **error description** is fed back as the tool result for the model to fix (⛔ exceptions never escape the loop, nor are they silently swallowed:
  every call is recorded in `calls` with `ok` and the error). Tool results are clipped to `TOOL_RESULT_MAX_CHARS` (so one tool cannot blow the window).
- ⛔ No union types in parameter schemas (`"type": ["integer", "null"]`): the engine crashes mid-stream when parsing such tool calls (the stream only carries
  `unhashable type: 'list'`, no `[DONE]`), and background tiers are always streamed => rejected as a programming error before the loop starts (`union_type_paths`;
  pitfall `docs/pitfalls/agent/mlx-vlm-protocol-gaps-with-agent-clients.md`). For optional parameters use a single type and leave them out of `required`.
- ⛔ Tools run synchronously in the caller's process: multi-step work with side effects such as running shell / editing files goes through Pi (`local_llm.agent.pi`), not here.
"""
from __future__ import annotations

import dataclasses
import json
from typing import Any, Callable, List, Mapping, Optional, Sequence

from local_llm.client import core as CL

#: Max chars of one tool result returned to the model (longer ones are clipped with a note).
TOOL_RESULT_MAX_CHARS = 8000
#: Stop reasons (beyond `core.STOP_REASONS`, the two that only the tool loop has).
STOP_MAX_STEPS = "max_steps"


@dataclasses.dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: Mapping[str, Any]          # JSON Schema(object)
    fn: Callable[..., Any]

    def spec(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": dict(self.parameters)}}


@dataclasses.dataclass
class LoopResult:
    result: CL.Result                      # result of the last step (text = final answer)
    steps: int
    calls: List[dict]                      # every tool call: {name, ok, error, chars} (⛔ no arguments / result content)
    messages: List[dict]                   # the whole conversation (incl. tool results; reuse it to continue the chat)
    stop_reason: str


def union_type_paths(schema: Any, path: str = "") -> List[str]:
    """Locations in a JSON Schema where `type` is an array (union type) (pure; `""` = top level, `a.b` = property path, `[]` = array items).
    Recurses into `properties` / `items` / `additionalProperties` / `anyOf` / `oneOf` / `allOf`."""
    out: List[str] = []
    if not isinstance(schema, Mapping):
        return out
    if isinstance(schema.get("type"), (list, tuple)):
        out.append(path or "<top level>")
    for name, sub in (schema.get("properties") or {}).items() if isinstance(schema.get("properties"), Mapping) else ():
        out += union_type_paths(sub, "%s.%s" % (path, name) if path else str(name))
    for key, suffix in (("items", "[]"), ("additionalProperties", "{}")):
        if isinstance(schema.get(key), Mapping):
            out += union_type_paths(schema[key], (path or "") + suffix)
    for key in ("anyOf", "oneOf", "allOf"):
        for i, sub in enumerate(schema.get(key) or ()) if isinstance(schema.get(key), (list, tuple)) else ():
            out += union_type_paths(sub, "%s<%s#%d>" % (path, key, i))
    return out


def call_tool(tools: Mapping[str, Tool], name: str, arguments: str) -> tuple:
    """Call one tool -> `(result text for the model, ledger row)` (the tool's own exceptions are caught here, ⛔ never raised)."""
    t = tools.get(name)
    if t is None:
        return "error: no tool named %r (available: %s)" % (name, ", ".join(sorted(tools))), {"name": name, "ok": False,
                                                                                   "error": "unknown_tool"}
    try:
        args = json.loads(arguments or "{}")
        if not isinstance(args, dict):
            raise ValueError("arguments must be a JSON object")
    except ValueError as e:
        return "error: arguments are not a valid JSON object (%s)" % e, {"name": name, "ok": False, "error": "bad_arguments"}
    try:
        out = t.fn(**args)
    except Exception as e:  # noqa: BLE001 -- tool errors go back to the model to fix; the loop does not crash
        return "error: %s: %s" % (type(e).__name__, e), {"name": name, "ok": False, "error": type(e).__name__}
    text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
    if len(text) > TOOL_RESULT_MAX_CHARS:
        text = text[:TOOL_RESULT_MAX_CHARS] + "\n…[result clipped, original length %d chars]" % len(text)
    return text, {"name": name, "ok": True, "error": "", "chars": len(text)}


def run(client, messages: Sequence[Mapping], tools: Sequence[Tool], *, purpose: str, max_tokens: int, budget_s: float,
        priority: str, max_steps: int, thinking: Optional[str] = None, temperature: float = 0.0,
        tool_choice: Any = "auto") -> LoopResult:
    """See the module docstring. `max_steps` is required (⛔ no default: how long the loop runs is the caller's decision)."""
    if not isinstance(max_steps, int) or max_steps < 1:
        raise ValueError("max_steps must be a positive integer")
    names = [t.name for t in tools]
    if len(set(names)) != len(names) or not names:
        raise ValueError("tools must be non-empty with unique names")
    unions = ["%s: %s" % (t.name, p) for t in tools for p in union_type_paths(t.parameters)]
    if unions:
        raise ValueError("tool parameter schemas must not use union types (the engine crashes when stream-parsing tool calls): %s -- use a single type; leave optional ones out of required"
                         % "; ".join(unions))
    table = {t.name: t for t in tools}
    specs = [t.spec() for t in tools]
    msgs: List[dict] = [dict(m) for m in messages]
    calls: List[dict] = []
    t0 = client.clock()
    last = CL.Result(failure=CL.FAIL_TIMEOUT, detail="not enough budget to start the first step")
    for step in range(1, max_steps + 1):
        left = float(budget_s) - (client.clock() - t0)
        if left < CL.MIN_ATTEMPT_S:
            return LoopResult(last, step - 1, calls, msgs, CL.STOP_TIMEOUT)
        r = client.chat(msgs, purpose=purpose, max_tokens=max_tokens, budget_s=left, priority=priority,
                        thinking=thinking, temperature=temperature, tools=specs, tool_choice=tool_choice)
        last = r
        if not r.ok or not r.tool_calls:
            return LoopResult(r, step, calls, msgs + ([{"role": "assistant", "content": r.text}] if r.ok else []),
                              r.stop_reason)
        msgs.append({"role": "assistant", "content": r.text or None, "tool_calls": r.tool_calls})
        for tc in r.tool_calls:
            fn = (tc or {}).get("function") or {}
            text, row = call_tool(table, str(fn.get("name") or ""), str(fn.get("arguments") or ""))
            calls.append(row)
            msgs.append({"role": "tool", "tool_call_id": str((tc or {}).get("id") or ""), "content": text})
    return LoopResult(last, max_steps, calls, msgs, STOP_MAX_STEPS)


def answered(out: LoopResult) -> bool:
    """Did this loop end with an **answer** (pure): `result.ok`, stop reason complete / truncated, and no `tool_calls`.
    ⛔ `out.result.ok` alone is not enough: when stopped at `max_steps` / `timeout`, `result` is the ok result of the last (tool-calling) step and its text is usually empty
    (pitfall docs/pitfalls/agent/toolloop-stop-keeps-the-last-tool-step.md)."""
    return bool(out.result.ok and out.stop_reason in (CL.STOP_COMPLETE, CL.STOP_TRUNCATED) and not out.result.tool_calls)
