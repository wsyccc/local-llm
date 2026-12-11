# -*- coding: utf-8 -*-
"""`local_llm.agent.toolloop` -- the simple tool loop over Python-function tools (no Pi). New module, no corresponding old tests.

End to end: real proxy -> fake engine (scripted to answer `tool_calls` first, then the final answer); tools are Python functions in this process. Expected values hand-written.
"""
from __future__ import annotations

import os
import sys

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.agent import toolloop as TL  # noqa: E402

ASK = [{"role": "user", "content": "Is it cold in Oslo today?"}]
WEATHER_SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}


def _calls(*pairs):
    """[(id, name, arguments)] -> one answer with tool_calls (non-streaming)."""
    tcs = [{"id": i, "type": "function", "function": {"name": n, "arguments": a}} for i, n, a in pairs]
    return LS.ok_json("", finish="tool_calls", tool_calls=tcs)


@pytest.fixture
def stack(tmp_path):
    made = []

    def make(*script):
        e = LS.FakeEngine(script)
        home = tmp_path / ("s%d" % len(made))
        home.mkdir()
        s = LS.Stack(home, e)
        made.append((s, e))
        return s, e
    yield make
    for s, e in made:
        s.close()
        e.close()


def _weather(log):
    def get_weather(city: str) -> str:
        log.append(city)
        return "sunny, 3°C"
    return TL.Tool("get_weather", "Get the weather for a city", WEATHER_SCHEMA, get_weather)


def test_loop_calls_python_functions_and_feeds_results_back(stack):
    """Goes red if: tool results are not fed back as role=tool (with tool_call_id) / the tools spec is not sent / tool_calls are treated as the end /
    the ledger row contains arguments or result content."""
    s, e = stack(_calls(("c1", "get_weather", '{"city": "Oslo"}')), LS.ok_json("Oslo is sunny today, 3 degrees, cold"))
    log = []
    out = TL.run(LS.Kit().client(s.base_url), ASK, [_weather(log)], purpose="t.tools", max_tokens=200, budget_s=60,
                 priority="interactive", max_steps=4)
    assert out.result.ok and out.result.text == "Oslo is sunny today, 3 degrees, cold" and out.stop_reason == "complete"
    assert out.steps == 2 and log == ["Oslo"]
    assert out.calls == [{"name": "get_weather", "ok": True, "error": "", "chars": 10}]   # len("sunny, 3°C")
    first = e.seen[0]["body"]
    assert first["tools"] == [{"type": "function", "function": {"name": "get_weather", "description": "Get the weather for a city",
                                                                "parameters": WEATHER_SCHEMA}}]
    assert first["tool_choice"] == "auto"
    second = e.seen[1]["body"]["messages"]
    assert second[0] == ASK[0]
    assert second[1]["role"] == "assistant" and second[1]["tool_calls"][0]["id"] == "c1"
    assert second[2] == {"role": "tool", "tool_call_id": "c1", "content": "sunny, 3°C"}
    assert out.messages[-1] == {"role": "assistant", "content": "Oslo is sunny today, 3 degrees, cold"}


def test_tool_errors_go_back_to_the_model_not_up_the_stack(stack):
    """Arguments not JSON / nonexistent tool called / the tool itself raises -> the error description is fed back as the tool result for the model to fix.
    Goes red if: exceptions escape the loop / are swallowed silently (not recorded in calls) / the error description is dropped instead of fed back."""
    def boom(city: str) -> str:
        raise ValueError("city not supported: " + city)
    tools = [TL.Tool("get_weather", "Get the weather", WEATHER_SCHEMA, boom)]
    s, e = stack(_calls(("a", "get_weather", "{city"), ("b", "rm_rf", "{}"), ("c", "get_weather", '{"city": "Mars"}')),
                 LS.ok_json("Sorry, I could not find it"))
    out = TL.run(LS.Kit().client(s.base_url), ASK, tools, purpose="t.tools", max_tokens=200, budget_s=60,
                 priority="interactive", max_steps=3)
    assert out.result.ok and out.stop_reason == "complete" and out.steps == 2
    assert [(c["name"], c["ok"], c["error"]) for c in out.calls] == [
        ("get_weather", False, "bad_arguments"), ("rm_rf", False, "unknown_tool"), ("get_weather", False, "ValueError")]
    tool_msgs = [m for m in e.seen[1]["body"]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["a", "b", "c"]
    assert all(m["content"].startswith("error: ") for m in tool_msgs)
    assert "get_weather" in tool_msgs[1]["content"] and "city not supported: Mars" in tool_msgs[2]["content"]


def test_max_steps_bounds_the_loop(stack):
    """The model keeps asking for tools -> stops at `max_steps` (`stop_reason = max_steps`). Goes red if: the loop is unbounded / asks one step too many."""
    s, e = stack(_calls(("x", "get_weather", '{"city": "Lima"}')))
    log = []
    out = TL.run(LS.Kit().client(s.base_url), ASK, [_weather(log)], purpose="t.tools", max_tokens=200, budget_s=60,
                 priority="interactive", max_steps=2)
    assert out.stop_reason == "max_steps" and out.steps == 2 and len(e.seen) == 2 and log == ["Lima", "Lima"]


def test_all_steps_share_one_budget(stack):
    """A slow tool (the injected clock advances 100s) -> remaining budget < one minimal attempt -> the next step is not started, `stop_reason = timeout`.
    Goes red if: each step gets its own `budget_s`."""
    now = [0.0]

    def slow(city: str) -> str:
        now[0] += 100.0
        return "sunny"
    s, e = stack(_calls(("x", "get_weather", '{"city": "Lima"}')), LS.ok_json("should never get this far"))
    out = TL.run(LS.Kit().client(s.base_url, clock=lambda: now[0]), ASK,
                 [TL.Tool("get_weather", "Get the weather", WEATHER_SCHEMA, slow)], purpose="t.tools", max_tokens=200,
                 budget_s=60, priority="interactive", max_steps=4)
    assert out.stop_reason == "timeout" and out.steps == 1 and len(e.seen) == 1


def test_failed_step_ends_the_loop_with_its_stop_reason(stack):
    s, e = stack(("json", 400, {"error": {"message": "bad"}}, {}))
    out = TL.run(LS.Kit().client(s.base_url), ASK, [_weather([])], purpose="t.tools", max_tokens=200, budget_s=60,
                 priority="interactive", max_steps=4)
    assert not out.result.ok and out.result.failure == "bad_request" and out.stop_reason == "rejected"
    assert out.steps == 1 and out.messages == ASK


def test_call_tool_truncates_big_results_and_refuses_non_object_arguments():
    t = {"big": TL.Tool("big", "", {"type": "object"}, lambda: "x" * 9000),
         "obj": TL.Tool("obj", "", {"type": "object"}, lambda: {"a": [1, 2]})}
    text, row = TL.call_tool(t, "big", "")
    assert text.startswith("x" * TL.TOOL_RESULT_MAX_CHARS) and "original length 9000 chars" in text and row["ok"]
    assert TL.call_tool(t, "obj", "{}") == ('{"a": [1, 2]}', {"name": "obj", "ok": True, "error": "", "chars": 13})
    text, row = TL.call_tool(t, "obj", "[1, 2]")
    assert text.startswith("error: ") and row == {"name": "obj", "ok": False, "error": "bad_arguments"}


def test_programming_errors_are_raised_before_any_request(stack):
    s, e = stack(LS.ok_json())
    c = LS.Kit().client(s.base_url)
    w = _weather([])
    for kw in (dict(max_steps=0), dict(max_steps=None)):
        with pytest.raises(ValueError):
            TL.run(c, ASK, [w], purpose="t.tools", max_tokens=10, budget_s=10, priority="interactive", **kw)
    with pytest.raises(ValueError):
        TL.run(c, ASK, [], purpose="t.tools", max_tokens=10, budget_s=10, priority="interactive", max_steps=2)
    with pytest.raises(ValueError):
        TL.run(c, ASK, [w, w], purpose="t.tools", max_tokens=10, budget_s=10, priority="interactive", max_steps=2)
    with pytest.raises(ValueError):                                       # the tier is still required (via client.chat)
        TL.run(c, ASK, [w], purpose="t.tools", max_tokens=10, budget_s=10, priority="", max_steps=2)
    assert e.seen == []


def test_union_typed_tool_parameters_are_refused_before_any_request(stack):
    """The engine crashes mid-stream on `"type": ["integer", "null"]` when stream-parsing tool calls (the stream only carries `unhashable type: 'list'`, no [DONE]),
    and background tiers are always streamed => union types are rejected as a programming error before the loop starts, and the error names which parameter of which tool.
    Goes red if: schemas are not checked (request sent and crashes on the engine) / only top-level properties are checked (array items, anyOf missed) / single types are rejected too."""
    s, e = stack(LS.ok_json())
    c = LS.Kit().client(s.base_url)
    page = {"type": "object", "properties": {"city": {"type": "string"}, "offset": {"type": ["integer", "null"]}}}
    nested = {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": ["string", "null"]}}}}
    alt = {"type": "object", "properties": {"when": {"anyOf": [{"type": ["string", "number"]}]}}}
    for name, schema, where in (("read_page", page, "offset"), ("pick", nested, "ids[]"), ("at", alt, "when")):
        tool = TL.Tool(name, "x", schema, lambda **kw: "ok")
        with pytest.raises(ValueError) as ei:
            TL.run(c, ASK, [tool], purpose="t.tools", max_tokens=10, budget_s=10, priority="background", max_steps=2)
        assert name in str(ei.value) and where in str(ei.value)
    assert e.seen == []
    assert TL.union_type_paths(WEATHER_SCHEMA) == []
    assert TL.union_type_paths(page) == ["offset"] and TL.union_type_paths(nested) == ["ids[]"]
    ok = TL.run(c, ASK, [_weather([])], purpose="t.tools", max_tokens=10, budget_s=30, priority="interactive",
                max_steps=1)
    assert ok.result.ok and len(e.seen) == 1                          # single types are sent as usual
