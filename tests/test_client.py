# -*- coding: utf-8 -*-
"""`local_llm.client.core` (generation calls) -- ported from the client part of the dev harness's `tests/test_localllm.py`, adapted to the new API.

Everything that can go through the real service does: a **real proxy** (`local_llm.serve.proxy`) in front of a fake engine on loopback (`tests/llmstack.py`),
=> capabilities / tier header / queue-budget header / preemption and machine reasons are all end-to-end. To see the client's **raw request headers** (the proxy strips the tier header),
or to shrink capability durations to sub-second, the client talks to the fake engine directly (it then also answers `/v1/capabilities`, i.e. a "fake proxy").
Expected values are always hand-written / hand-computed, ⛔ never derived from the code under test. Each test states "goes red if".
"""
from __future__ import annotations

import json
import os
import sys
import threading

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.client import capabilities as CAPS  # noqa: E402
from local_llm.client import core as CL  # noqa: E402
from local_llm.client import reach as R  # noqa: E402
from local_llm.serve import config as SC  # noqa: E402

MSGS = LS.MSGS
PNG_1x1 = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1).to_bytes(4, "big") + (1).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"


@pytest.fixture
def engine():
    made = []

    def make(*script, **kw):
        e = LS.FakeEngine(script, **kw)
        made.append(e)
        return e
    yield make
    for e in made:
        e.close()


@pytest.fixture
def stack(tmp_path, engine):
    """`stack(*scripts, **Stack kwargs)` -> (real proxy, fake engine)."""
    made = []

    def make(*script, **kw):
        e = engine(*script)
        home = tmp_path / ("s%d" % len(made))
        home.mkdir()
        s = LS.Stack(home, e, **kw)
        made.append(s)
        return s, e
    yield make
    for s in made:
        s.close()


@pytest.fixture
def direct(tmp_path, engine):
    """`direct(*scripts, queue_wait=…)` -> a fake proxy the client talks to directly (raw request headers visible; queue cap in capabilities can be shrunk)."""
    def make(*script, queue_wait=None, **model_over):
        caps = LS.caps_dict(tmp_path, **model_over)
        if queue_wait is not None:
            caps["queue_wait_max_s"] = {"interactive": queue_wait, "background": queue_wait}
        return engine(*script, caps=caps)
    return make


# ══════════════════════ Assembly ══════════════════════

def test_stream_assembles_text_tool_calls_usage_and_feeds_on_delta(stack):
    """Goes red if: SSE joining across chunks / `\\r\\n` separators / merging tool_calls by index / taking usage from the tail chunk breaks anywhere."""
    chunks = LS.sse(
        {"choices": [{"delta": {"role": "assistant"}}]},
        {"choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"content": "lo"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                                "function": {"name": "get_pod", "arguments": "{\"po"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "d\": \"p2\"}"}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}],
         "usage": {"prompt_tokens": 50, "completion_tokens": 9, "prompt_tokens_details": {"cached_tokens": 32}}},
        sep=b"\r\n\r\n")
    s, _e = stack(("sse", chunks))
    k = LS.Kit()
    got = []
    r = k.client(s.base_url).chat(MSGS, purpose="t.stream", max_tokens=100, budget_s=30, priority="interactive",
                                  stream=True, on_delta=got.append)
    assert r.ok and r.text == "Hello" and got == ["Hel", "lo"], (r.failure, r.detail)
    assert r.tool_calls == [{"id": "c1", "type": "function",
                             "function": {"name": "get_pod", "arguments": "{\"pod\": \"p2\"}"}}]
    assert r.finish_reason == "tool_calls" and r.stop_reason == "complete"
    assert r.usage == {"prompt_tokens": 50, "completion_tokens": 9, "cached_tokens": 32}


CUT = ("sse", LS.sse({"choices": [{"delta": {"content": "half"}}]}, done=False))
WHOLE = ("sse", LS.sse({"choices": [{"delta": {"content": "whole"}}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]}))


def test_bare_eof_before_done_is_a_transport_failure_and_is_retried(direct):
    """When the proxy itself is SIGKILLed (cannot append an error event) the client sees a bare cut stream = transport failure.
    Goes red if: it is classified back to bad_response (advice=fallback, caller switches models immediately) -> no retry; or it still retries after text was handed to on_delta
    (caller assembles "halfhalf…")."""
    e = direct(CUT, WHOLE)
    k = LS.Kit()
    r = k.client(e.base_url).chat(MSGS, purpose="t.cut", max_tokens=100, budget_s=30, priority="interactive", stream=True)
    assert r.ok and r.text == "whole", (r.failure, r.detail)
    assert [a["failure"] for a in r.attempts] == ["unreachable", "ok"] and k.slept == [2.0]   # first BACKOFF_S step, hand-written
    e2 = direct(CUT)
    k2 = LS.Kit()
    got = []
    r2 = k2.client(e2.base_url).chat(MSGS, purpose="t.cut", max_tokens=100, budget_s=30, priority="interactive",
                                     stream=True, on_delta=got.append)
    assert not r2.ok and r2.failure == "unreachable" and r2.advice == "defer_or_fallback" and r2.text == ""
    assert got == ["half"] and len(r2.attempts) == 1 and k2.slept == []


def test_engine_cut_through_the_proxy_is_unavailable_with_the_proxys_retry_after(stack):
    """Engine disconnects before the stream ends -> the real proxy appends an error event (code 503, retry_after = the 30s engine-down step, reason engine_cut).
    Goes red if: the client ignores in-stream error events (treats it as a cut stream, BACKOFF_S 2s) / ignores retry_after / drops the reason."""
    s, e = stack(CUT, WHOLE)
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.cut", max_tokens=100, budget_s=60, priority="interactive", stream=True)
    assert r.ok and r.text == "whole", (r.failure, r.detail)
    assert k.slept == [30.0] and len(e.seen) == 2
    assert (r.attempts[0]["failure"], r.attempts[0]["reason"]) == ("unavailable", "engine_cut")


def test_non_stream_parses_message_tool_calls_and_usage(stack):
    calls = [{"id": "x", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    s, e = stack(LS.ok_json("", tool_calls=calls))
    r = LS.Kit().client(s.base_url).chat(MSGS, purpose="t.json", max_tokens=100, budget_s=30, priority="interactive")
    assert e.seen[0]["body"]["stream"] is False                 # only the interactive tier is really sent non-streaming (background is always streamed)
    assert r.ok and r.tool_calls == calls
    assert r.usage == {"prompt_tokens": 11, "completion_tokens": 3, "cached_tokens": 4}


def test_request_body_is_explicit_and_passes_tools_through(stack):
    """Request body the engine receives (via the real proxy). Goes red if: temperature / thinking switch not written (engine defaults), effort field sent with thinking off,
    chat_template_kwargs (ignored by the engine) sent, model lacks purpose, tools / tool_choice rewritten or dropped, stream not asking for tail usage, no seed."""
    tools = [{"type": "function", "function": {"name": "get_pod", "parameters": {"type": "object"}}}]
    s, e = stack(LS.sse_text("x"))
    r = LS.Kit().client(s.base_url).chat(MSGS, purpose="card.dispatch", max_tokens=77, budget_s=30,
                                         priority="interactive", stream=True, tools=tools, tool_choice="auto")
    assert r.ok
    b = e.seen[0]["body"]
    assert set(b) == {"model", "messages", "max_tokens", "temperature", "stream", "enable_thinking", "seed",
                      "stream_options", "tools", "tool_choice"}
    assert b["model"] == "local_llm/card.dispatch" and b["max_tokens"] == 77 and b["temperature"] == 0.0
    assert b["enable_thinking"] is False
    assert b["stream"] is True and b["stream_options"] == {"include_usage": True}
    assert b["tools"] == tools and b["tool_choice"] == "auto" and b["messages"] == MSGS
    assert isinstance(b["seed"], int) and 1 <= b["seed"] <= 2 ** 31 - 1 and r.seed == b["seed"]


def test_request_headers_carry_key_priority_and_queue_budget(direct):
    """Raw request headers via the direct fake proxy. Hand-computed queue budget: budget 30 - (first-byte base 20 + est. 14 tokens / 200 + non-streaming generation 20 / 8) = 7.43 -> 7.
    Goes red if: key / tier header / queue-budget header missing, or the queue budget uses the total budget (30)."""
    e = direct(LS.ok_json())
    r = LS.Kit().client(e.base_url).chat(MSGS, purpose="t.hdr", max_tokens=20, budget_s=30, priority="interactive")
    assert r.ok
    h = e.seen[0]["headers"]
    assert e.seen[0]["path"] == "/v1/chat/completions" and h["authorization"] == "Bearer " + LS.WORK_KEY
    assert h["x-qwen-priority"] == "interactive" and h["x-qwen-max-queue-s"] == "7"
    assert h["accept"] == "application/json"


def _caps(**over) -> CAPS.Caps:
    base = dict(api_version=1, server_version="t", model_id="m", context_window=65536, vision=True, engine_profile="p",
                thinking_switch_field="enable_thinking", thinking_effort_field="reasoning_effort",
                thinking_efforts=("low", "medium", "xhigh"), thinking_ignored_fields=("chat_template_kwargs",),
                priorities=("interactive", "background"), priority_header="X-Qwen-Priority",
                queue_budget_header="X-Qwen-Max-Queue-S", queue_wait_max_s={"interactive": 10.0, "background": 15.0},
                reasons=(), caveats=(), embed=None)
    base.update(over)
    return CAPS.Caps(**base)


def _body(thinking_body, extra=None, **kw):
    return CL.build_body(MSGS, purpose="p", max_tokens=1, temperature=0, stream=False, thinking_body=thinking_body,
                         seed=7, tools=None, tool_choice=None, response_format=None, extra=extra, **kw)


def test_extra_cannot_override_a_managed_field():
    with pytest.raises(ValueError):
        _body({"enable_thinking": False}, extra={"model": "qwen"})
    with pytest.raises(ValueError):
        _body({"enable_thinking": False}, extra={"enable_thinking": True})
    with pytest.raises(ValueError):                              # fields the server says the engine ignores: pointless, not sent
        _body({"enable_thinking": False}, extra={"chat_template_kwargs": {"enable_thinking": True}},
              forbidden_fields=("chat_template_kwargs",))
    assert _body({"enable_thinking": False}, extra={"top_p": 0.9})["top_p"] == 0.9


def test_thinking_fields_follow_the_server_capabilities():
    """The Qwen3.8 template only accepts low / medium / xhigh (anything else makes the engine 500); sending only the effort field turns thinking on => when off, ⛔ no effort field.
    Goes red if: effort written with thinking off / top-level switch missing with thinking on / an effort not offered by the server let through / field names hard-coded instead of read from capabilities."""
    caps = _caps()
    assert CL.thinking_fields(None, caps) == {"enable_thinking": False}
    for ok in ("low", "medium", "xhigh"):
        assert CL.thinking_fields(ok, caps) == {"enable_thinking": True, "reasoning_effort": ok}
    for bad in ("high", "minimal", "none", "off", ""):
        with pytest.raises(ValueError):
            CL.thinking_fields(bad, caps)
    other = _caps(thinking_switch_field="think", thinking_effort_field="depth", thinking_efforts=("deep",))
    assert CL.thinking_fields("deep", other) == {"think": True, "depth": "deep"}
    assert CL.thinking_fields(None, other) == {"think": False}


def test_extra_cannot_smuggle_the_effort_field_or_a_seed(stack):
    """With thinking off, `extra={"reasoning_effort": …}` would secretly turn thinking on; `extra={"seed": …}` would stop retries from changing the seed.
    Goes red if: `extra` only checks "keys already in the body" (the effort field is absent when thinking is off, seed absent when unpinned) -> sent."""
    s, e = stack(LS.ok_json())
    c = LS.Kit().client(s.base_url)
    for extra in ({"reasoning_effort": "low"}, {"enable_thinking": True}, {"seed": 3}):
        with pytest.raises(ValueError):
            c.chat(MSGS, purpose="t.extra", max_tokens=20, budget_s=30, priority="interactive", extra=extra)
    assert e.seen == []


# ══════════════════════ Backoff / degrade (via the real proxy) ══════════════════════

def test_503_with_retry_after_is_waited_out_within_budget(stack):
    s, _e = stack(("json", 503, {"error": {"message": "loading"}}, {"Retry-After": "7"}), LS.ok_json("ready now"))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.503", max_tokens=50, budget_s=60, priority="interactive")
    assert r.ok and r.text == "ready now"
    assert k.slept == [7.0]                                   # honors the service's Retry-After, not its own sequence
    assert [a["failure"] for a in r.attempts] == ["unavailable", "ok"]


def test_retry_after_beyond_budget_hands_back_at_once_with_defer_advice(stack):
    """Goes red if: it waits regardless of the budget (a 120s Retry-After stalls a caller that only gave 30s)."""
    s, e = stack(("json", 503, {"error": {"message": "loading"}}, {"Retry-After": "120"}))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.503", max_tokens=50, budget_s=30, priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_UNAVAILABLE
    assert r.advice == CL.ADVICE_DEFER and r.retry_after_s == 120.0
    assert k.slept == [] and len(e.seen) == 1


def test_429_without_retry_after_uses_the_backoff_sequence(stack):
    busy = ("json", 429, {"error": {"message": "busy"}}, {})
    s, _e = stack(busy, busy, LS.ok_json())
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.429", max_tokens=50, budget_s=60, priority="interactive")
    assert r.ok and k.slept == [2.0, 5.0]


def test_401_refetches_the_key_once_then_gives_up(stack):
    """The real proxy checks keys: both wrong -> two 401s, the second key fetch is forced; the engine never sees a request."""
    s, e = stack(LS.ok_json())
    k = LS.Kit(keys=("stale-key-1", "stale-key-2"))
    r = k.client(s.base_url).chat(MSGS, purpose="t.401", max_tokens=50, budget_s=60, priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_AUTH and r.advice == CL.ADVICE_FALLBACK and r.stop_reason == "rejected"
    assert k.key_calls == [False, True] and len(r.attempts) == 2 and e.seen == []
    assert "stale-key-1" not in r.detail and "stale-key-2" not in r.detail


def test_401_then_rotated_key_succeeds(stack):
    s, e = stack(LS.ok_json("fine after key refetch"))
    k = LS.Kit(keys=("stale-key-1", LS.WORK_KEY))
    r = k.client(s.base_url).chat(MSGS, purpose="t.401", max_tokens=50, budget_s=60, priority="interactive")
    assert r.ok and r.text == "fine after key refetch" and k.slept == [] and k.key_calls == [False, True] and len(e.seen) == 1


def test_403_from_upstream_is_not_retried(stack):
    s, e = stack(("json", 403, {"error": {"message": "source address not in the allowlist"}}, {}))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.403", max_tokens=50, budget_s=60, priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_FORBIDDEN and r.advice == CL.ADVICE_FALLBACK
    assert len(e.seen) == 1 and k.slept == [] and "allowlist" in r.detail


def test_peer_outside_the_proxy_allowlist_is_forbidden_before_any_key(stack):
    """The real proxy's source allowlist rejects this host -> capabilities 403 -> `forbidden`; no key fetch, no generation request, no backoff."""
    s, e = stack(LS.ok_json(), allowed=("127.0.0.2",))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.403", max_tokens=50, budget_s=60, priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_FORBIDDEN and r.stop_reason == "rejected"
    assert k.key_calls == [] and k.slept == [] and e.seen == []


def test_bad_request_is_not_retried(stack):
    s, e = stack(("json", 400, {"error": {"message": "bad"}}, {}))
    r = LS.Kit().client(s.base_url).chat(MSGS, purpose="t.400", max_tokens=50, budget_s=60, priority="interactive")
    assert r.failure == CL.FAIL_BAD_REQUEST and len(e.seen) == 1 and r.stop_reason == "rejected"


def test_unreachable_is_retried_inside_the_budget_then_handed_back(stack):
    """Unreachable backs off per BACKOFF_S (2, 5, 15) within budget. Two phases: (1) unreachable from the start (capabilities not cached) -- the capabilities request backs off the same way,
    ⛔ do not degrade immediately just because nothing is cached (the seconds of a proxy restart); (2) capabilities cached, then the proxy disappears -- the generation request backs off, MAX_ATTEMPTS total.
    Goes red if: either phase does not back off / the backoff sequence changes / a key is fetched while unreachable."""
    k = LS.Kit()
    r = k.client("http://127.0.0.1:%d/v1" % LS.closed_port()).chat(MSGS, purpose="t.down", max_tokens=50, budget_s=60,
                                                                    priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_UNREACHABLE and r.advice == CL.ADVICE_DEFER
    assert k.slept == [2.0, 5.0, 15.0] and k.key_calls == [] and r.attempts == []
    s, _e = stack(LS.ok_json())
    k2 = LS.Kit()
    c = k2.client(s.base_url)
    assert c.chat(MSGS, purpose="t.up", max_tokens=50, budget_s=60, priority="interactive").ok
    s.close()
    r2 = c.chat(MSGS, purpose="t.down", max_tokens=50, budget_s=60, priority="interactive")
    assert not r2.ok and r2.failure == CL.FAIL_UNREACHABLE and r2.stop_reason == "unavailable"
    assert k2.slept == [2.0, 5.0, 15.0] and len(r2.attempts) == 4


def test_first_byte_timeout_is_bounded_by_the_budget(stack):
    """Goes red if: the header wait is not clamped to the total budget (waits the full 5s) / the budget running out is reported as "timed out waiting for response headers" (looks like an engine stall)."""
    s, _e = stack(("hang", 5))
    r = LS.Kit().client(s.base_url).chat(MSGS, purpose="t.hang", max_tokens=50, budget_s=1.5, priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_TIMEOUT and r.stop_reason == "timeout" and r.duration_s < 4
    assert r.detail.startswith("total budget spent: still waiting for response headers, request has run "), r.detail


THINK = LS.sse({"choices": [{"delta": {"reasoning_content": "hmm"}}]}, done=False)


def test_budget_cut_of_a_flowing_stream_says_budget_not_idle(stack):
    """Field case (2026-11-01, a drafting job): the thinking part kept streaming (max 0.73s between chunks), what ran out was the caller's total budget, yet the old message said
    "no new stream data for 60s", sending the caller to debug proxy buffering. Here the fake engine emits a thinking chunk every 0.05s with a 1.5s total budget.
    Goes red if: the timeout message only looks at the phase's own cap (`IDLE_TIMEOUT_S`) and not at the wait actually being capped by the remaining total budget;
    / it becomes retryable or changes failure class (contract: failure class stays timeout, no retry)."""
    s, e = stack(("drip", THINK, 0.05, 400))
    r = LS.Kit().client(s.base_url).chat(MSGS, purpose="t.drip", max_tokens=50, budget_s=1.5, priority="interactive",
                                         stream=True, thinking="medium")
    assert not r.ok and r.failure == CL.FAIL_TIMEOUT and r.stop_reason == "timeout" and r.duration_s < 4
    assert r.detail.startswith("total budget spent: stream was still producing (previous chunk "), r.detail
    assert "no new stream data" not in r.detail and len(r.attempts) == 1 and len(e.seen) == 1


def test_a_real_stall_still_reads_as_no_new_data(direct, monkeypatch):
    """The opposite: really stuck (no data after one chunk) with plenty of total budget -> the old message "no new stream data for Ns mid-stream"; stuck before any text -> "timed out waiting for the first byte".
    `IDLE_TIMEOUT_S` shrunk to 1s, first-byte base shrunk to 1s (hand-computed 1 + 14/200 = 1.07 -> 1s).
    Goes red if: everything is reported as "total budget spent" (a truly stuck stream blamed on the budget, so the caller raises the budget)."""
    monkeypatch.setattr(CL, "IDLE_TIMEOUT_S", 1.0)
    monkeypatch.setattr(CL, "FIRST_BYTE_BASE_S", 1.0)
    rel = threading.Event()
    e = direct(("hold", LS.sse({"choices": [{"delta": {"content": "half"}}]}, done=False), rel), ("hold", b"", rel))
    k = LS.Kit()
    try:
        r = k.client(e.base_url).chat(MSGS, purpose="t.stall", max_tokens=50, budget_s=30, priority="interactive",
                                      stream=True)
        r2 = k.client(e.base_url).chat(MSGS, purpose="t.stall", max_tokens=50, budget_s=30, priority="interactive",
                                       stream=True)
    finally:
        rel.set()
    assert (r.failure, r.stop_reason, r.detail) == ("timeout", "timeout", "no new stream data for 1s mid-stream")
    assert (r2.failure, r2.stop_reason, r2.detail) == ("timeout", "timeout", "timed out waiting for the first byte (1s)")


@pytest.mark.parametrize("case", ["off", "context", "vision", "no_key", "not_allowlisted"])
def test_prechecks_never_send_a_request(stack, case):
    """Goes red if: any pre-check is removed (it would really be sent / waste a prefill round to find out); a key is fetched although a pre-check failed.
    vision: the server's engine profile is dspark-dflash2 (measured: cannot see images, capability `model.vision=false`) -- the client refuses because the server says so, ⛔ not hard-coded."""
    s, e = stack(LS.ok_json(), **({"engine_profile": "dspark-dflash2"} if case == "vision" else {}))
    k = LS.Kit()
    kw = {}
    msgs = MSGS
    key_fn = k.key
    if case == "off":
        kw = dict(off_env="LOCAL_LLM_OFF", env={"LOCAL_LLM_OFF": "1"})
    elif case == "context":
        msgs = [{"role": "user", "content": "数" * (65536 + 1)}]   # CJK on purpose: each CJK char estimates as 1 token -> longer than the server's window
    elif case == "vision":
        msgs = [{"role": "user", "content": [CL.text_part("look at the image"), CL.image_part(PNG_1x1)]}]
    elif case == "not_allowlisted":
        kw = dict(route=lambda: R.Route(R.KIND_BLOCKED, machine="nas", why="host nas is not on the direct-connect list"))
    else:
        def key_fn(force=False):
            k.key_calls.append(force)
            raise RuntimeError("caller's secret store unreachable")
    r = k.client(s.base_url, key=key_fn, **kw).chat(msgs, purpose="t.pre", max_tokens=100, budget_s=30,
                                                     priority="interactive")
    want = {"off": "disabled", "context": "context_overflow", "vision": "vision_unsupported", "no_key": "no_key",
            "not_allowlisted": "not_allowlisted"}[case]
    assert not r.ok and r.failure == want and r.advice == CL.ADVICE_FALLBACK and r.stop_reason == "rejected"
    assert e.seen == []
    assert k.key_calls == ([False] if case == "no_key" else [])


@pytest.mark.parametrize("bad", [dict(purpose="has spaces"), dict(max_tokens=0), dict(budget_s=0), dict(priority=None),
                                 dict(priority="")])
def test_missing_decisions_are_programming_errors(bad):
    """⛔ No defaults: purpose / output cap / budget / tier are the caller's decisions. These raise before contacting the service (the address is a port nobody listens on)."""
    kw = dict(purpose="ok", max_tokens=10, budget_s=10, priority="interactive")
    kw.update(bad)
    c = LS.Kit().client("http://127.0.0.1:%d/v1" % LS.closed_port())
    with pytest.raises(ValueError):
        c.chat(MSGS, **kw)
    with pytest.raises(ValueError):
        c.run(MSGS, validate=lambda t: [], **kw)


def test_priority_has_no_default_and_unknown_priority_is_a_programming_error(stack):
    s, e = stack(LS.ok_json())
    c = LS.Kit().client(s.base_url)
    with pytest.raises(TypeError):
        c.chat(MSGS, purpose="ok", max_tokens=10, budget_s=10)                  # noqa -- the signature has no default
    with pytest.raises(ValueError):
        c.chat(MSGS, purpose="ok", max_tokens=10, budget_s=10, priority="urgent")  # not among the server's priorities
    assert e.seen == []


def test_client_constructor_needs_an_address_and_a_caller():
    with pytest.raises(ValueError):
        CL.Client(base_url="", key=lambda force=False: "k", caller="me")
    with pytest.raises(ValueError):
        CL.Client(base_url="http://127.0.0.1:9/v1", key=lambda force=False: "k", caller="")


# ══════════════════════ Ledger / run ══════════════════════

def test_ledger_row_has_counts_but_no_content(stack):
    """Goes red if: prompt / answer / key appears in the ledger; tier / thinking effort / seed / stop reason / server engine profile is missing."""
    secret_prompt = "private-ticket-content-7d3f"
    s, _e = stack(LS.ok_json("private-answer-content-91ac"))
    k = LS.Kit()
    r = k.client(s.base_url).chat([{"role": "user", "content": secret_prompt}], purpose="t.ledger", max_tokens=50,
                                  budget_s=30, priority="interactive")
    assert r.ok and len(k.rows) == 1
    row = k.rows[0]
    blob = json.dumps(row, ensure_ascii=False)
    assert secret_prompt not in blob and "91ac" not in blob and LS.WORK_KEY not in blob
    assert (row["executed_by"], row["caller"], row["purpose"], row["model"]) == (
        "local_llm", "work", "t.ledger", "local_llm/t.ledger")
    assert (row["status"], row["stop_reason"], row["priority"], row["thinking"], row["stream"]) == (
        "done", "complete", "interactive", "off", False)
    assert (row["prompt_tokens"], row["completion_tokens"], row["cached_tokens"]) == (11, 3, 4)
    assert row["seed"] == r.seed and isinstance(row["seed"], int) and row["profile"] == "vlm-dflash2"
    assert [a["failure"] for a in row["attempts"]] == ["ok"]


def test_run_corrects_once_and_records_a_single_row(stack):
    s, e = stack(LS.ok_json("first draft"), LS.ok_json("second draft"))
    k = LS.Kit()
    r = k.client(s.base_url).run(MSGS, validate=lambda t: [] if t == "second draft" else ["missing source"], purpose="t.run",
                                 max_tokens=50, budget_s=60, priority="interactive")
    assert r.ok and r.text == "second draft" and r.corrected == 1 and r.fixed_problems == ["missing source"]
    second = e.seen[1]["body"]["messages"]
    assert second[-2] == {"role": "assistant", "content": "first draft"}
    assert second[-1]["role"] == "user" and "missing source" in second[-1]["content"]
    assert len(k.rows) == 1 and k.rows[0]["corrected"] == 1
    assert k.rows[0]["prompt_tokens"] == 22                     # 11 per round, summed


def test_run_gives_up_after_one_correction(stack):
    """Goes red if: correction rounds are not capped (one bounded correction, then hand back to the caller)."""
    s, e = stack(LS.ok_json("always wrong"))
    r = LS.Kit().client(s.base_url).run(MSGS, validate=lambda t: ["number not in the source text"], purpose="t.run", max_tokens=50,
                                        budget_s=60, priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_INVALID_OUTPUT and r.advice == CL.ADVICE_FALLBACK
    assert len(e.seen) == 2 and r.text == "" and r.problems == ["number not in the source text"] and r.stop_reason == "error"


def test_run_tells_the_model_it_was_cut_off_not_just_that_json_is_broken(stack):
    """Observed: both rounds were truncated at max_tokens, the correction note only said "JSON not closed", and round two was just as long.
    Goes red if: on truncation, "too long, truncated" is not put into the correction note."""
    s, e = stack(LS.ok_json('{"v": 1, "points": ["half written', finish="length"), LS.ok_json("short one"))
    r = LS.Kit().client(s.base_url).run(MSGS, validate=lambda t: [] if t == "short one" else ["not a valid JSON object"],
                                        purpose="t.cut", max_tokens=50, budget_s=60, priority="interactive")
    assert r.ok and r.corrected == 1
    fix = e.seen[1]["body"]["messages"][-1]["content"]
    assert "truncated" in fix and "50" in fix and "not a valid JSON object" in fix


def test_truncated_answer_fails_validation_even_if_the_validator_is_happy(stack):
    s, e = stack(LS.ok_json("partial", finish="length"))
    r = LS.Kit().client(s.base_url).run(MSGS, validate=lambda t: [], purpose="t.cut", max_tokens=50, budget_s=60,
                                        priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_INVALID_OUTPUT and len(e.seen) == 2


def test_client_refuses_only_what_the_server_window_cannot_hold(stack):
    """Hard cap = window from server capabilities (temporarily deployed model 65536) - output 100 - margin 1024 = 64412. Each CJK char estimates as 1 token + template 8:
    40,000 chars = 40,008 -> sent; 64,405 chars = 64,413 -> not sent (pre-check, nothing goes out); 64,404 chars = 64,412 -> sent.
    Goes red if: the window is hard-coded to another number / output and margin not subtracted / rejected by the packing budget instead."""
    s, e = stack(LS.ok_json())
    c = LS.Kit().client(s.base_url)
    r = c.chat([{"role": "user", "content": "数" * 40000}], purpose="t.long", max_tokens=100, budget_s=60,   # CJK on purpose: 1 token per char
               priority="interactive")
    assert r.ok and len(e.seen) == 1, (r.failure, r.detail)
    r = c.chat([{"role": "user", "content": "数" * 64405}], purpose="t.long", max_tokens=100, budget_s=60,
               priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_CONTEXT and len(e.seen) == 1
    r = c.chat([{"role": "user", "content": "数" * 64404}], purpose="t.long", max_tokens=100, budget_s=60,
               priority="interactive")
    assert r.ok and len(e.seen) == 2, (r.failure, r.detail)


# ══════════════════════ Tiers / streaming / preemption (via the real proxy) ══════════════════════

def test_background_always_streams_and_the_proxy_sees_the_declared_priority(stack):
    """Background requests can only be preempted when streamed => always streamed regardless of the caller's stream; the tier header reaches the proxy (its usage log records it).
    Goes red if: background sent with stream=False / no tier header (the proxy records the caller's declared tier) / the ledger does not record the tier and streaming actually used."""
    s, e = stack(LS.sse_text("x"))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.bg", max_tokens=20, budget_s=30, priority="background", stream=False)
    assert r.ok and r.text == "x"
    assert e.seen[0]["body"]["stream"] is True
    assert (k.rows[0]["priority"], k.rows[0]["stream"]) == ("background", True)
    row = s.usage_rows("work", 1)[0]
    assert (row["priority"], row["stream"], row["queue"]) == ("background", True, "admitted")
    r2 = k.client(s.base_url).run(MSGS, validate=lambda t: [], purpose="t.run-bg", max_tokens=20, budget_s=30,
                                  priority="background")
    assert r2.ok and e.seen[1]["body"]["stream"] is True and k.rows[1]["priority"] == "background"


def test_batch_always_streams_too(stack):
    """The batch tier is preempted too (by both background and interactive) => also always streamed. Goes red if: streaming is forced only for the literal background."""
    s, e = stack(LS.sse_text("y"))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.batch", max_tokens=20, budget_s=30, priority="batch", stream=False)
    assert r.ok and r.text == "y" and e.seen[0]["body"]["stream"] is True
    row = s.usage_rows("work", 1)[0]
    assert (row["priority"], row["stream"], row["queue"]) == ("batch", True, "admitted")


def test_interactive_is_sent_as_declared(stack):
    """Caller gideon declares interactive as its default tier in the deployment; the work side declares background -- when work explicitly sends interactive, the proxy must record interactive."""
    s, e = stack(LS.ok_json("ok"))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.fg", max_tokens=20, budget_s=30, priority="interactive")
    assert r.ok and e.seen[0]["body"]["stream"] is False and k.rows[0]["priority"] == "interactive"
    r2 = k.client(s.base_url).run(MSGS, validate=lambda t: [], purpose="t.fg2", max_tokens=20, budget_s=30,
                                  priority="interactive")
    assert r2.ok
    assert [x["priority"] for x in s.usage_rows("work", 2)] == ["interactive", "interactive"]


def test_json_answer_to_a_stream_request_is_parsed_not_crashed(stack):
    """Goes red if: a whole JSON body is read the SSE way -> the socket is already reclaimed, settimeout raises OSError ("never raises" broken)."""
    s, _e = stack(LS.ok_json("whole body reply"))
    r = LS.Kit().client(s.base_url).chat(MSGS, purpose="t.mixed", max_tokens=20, budget_s=30, stream=True,
                                         priority="interactive")
    assert r.ok and r.text == "whole body reply"


def _preempt(stack, *, on_delta=None, budget_s=60, **kw):
    """Real preemption: work's background stream emitted one "half" chunk on the engine and hangs -> an interactive request from gideon arrives -> the proxy cuts the background engine connection and appends
    an error event to the background stream (code 503, retry_after 10, reason preempted). -> (background result, work's Kit, fake engine, interactive result). `kw` is passed as is to the background `chat`."""
    rel = threading.Event()
    s, e = stack(("hold", LS.sse({"choices": [{"delta": {"content": "half"}}]}, done=False), rel), LS.ok_json("interactive"),
                 LS.sse_text("full"))
    k = LS.Kit()
    out = {}
    th = threading.Thread(target=lambda: out.update(r=k.client(s.base_url).chat(
        MSGS, purpose="t.bg", max_tokens=20, budget_s=budget_s, priority="background", on_delta=on_delta, **kw)))
    th.start()
    try:
        assert e.got(1), "background request never reached the engine"
        fg = LS.Kit(keys=(LS.GIDEON_KEY,)).client(s.base_url, caller="gideon").chat(
            MSGS, purpose="t.fg", max_tokens=20, budget_s=30, priority="interactive")
        th.join(30)
        assert not th.is_alive()
    finally:
        rel.set()
    return out["r"], k, e, fg


def test_real_preemption_waits_the_proxys_retry_after_then_retries(stack):
    """Goes red if: the proxy's in-stream error event is not recognized (treated as a cut stream with BACKOFF_S) / retry_after (10s, `config.PREEMPTED_RETRY_AFTER_S`) is ignored
    / the reason is lost from the attempt record."""
    r, k, e, fg = _preempt(stack)
    assert fg.ok and fg.text == "interactive"
    assert r.ok and r.text == "full" and r.stop_reason == "complete", (r.failure, r.detail)
    assert k.slept == [10.0] and len(e.seen) == 3
    assert [(a["failure"], a.get("reason", "")) for a in r.attempts] == [("unavailable", "preempted"), ("ok", "")]


def test_real_preemption_after_on_delta_got_text_is_not_retried(stack):
    """Goes red if: it retries after content was delivered -> on_delta hands over "half" again (caller assembles "halfhalf…")."""
    got = []
    r, k, e, _fg = _preempt(stack, on_delta=got.append)
    assert not r.ok and r.failure == CL.FAIL_UNAVAILABLE and r.advice == CL.ADVICE_DEFER and r.retry_after_s == 10.0
    assert r.reason == "preempted" and r.stop_reason == "preempted"
    assert got == ["half"] and len(e.seen) == 2 and k.slept == []


# ══════════════════════ Minimum time left per attempt (`min_attempt_s`) ══════════════════════

def test_preempted_retry_is_not_started_without_min_attempt_s_left(stack):
    """Field case (2026-11-06, a drafting job): a thinking round takes 300s+, and after preemption it restarted with only tens of seconds left -> cut at the total budget, whole round wasted, engine occupied for nothing.
    Here: budget 60s, preempted (proxy says come back in 10s), caller says an attempt needs at least 55s => 10 + 55 > 60, not started; returns preempted + 10s (caller comes back next tick).
    Goes red if: the retry gate only uses the library floor `MIN_ATTEMPT_S` (ignores the caller's `min_attempt_s`)."""
    r, k, e, fg = _preempt(stack, min_attempt_s=55)
    assert fg.ok
    assert not r.ok and r.failure == CL.FAIL_UNAVAILABLE and r.advice == CL.ADVICE_DEFER and r.retry_after_s == 10.0
    assert r.reason == "preempted" and r.stop_reason == "preempted"
    assert k.slept == [] and len(e.seen) == 2                   # one background + one interactive; no second background
    assert "at least 55s" in r.detail
    assert [(a["failure"], a.get("reason", "")) for a in r.attempts] == [("unavailable", "preempted")]


def test_preempted_retry_still_runs_when_min_attempt_s_fits(stack):
    """Same preemption, caller says an attempt needs at least 40s => 10 + 40 < 60 (10s left for the preemption steps), so it waits 10s, retries and succeeds.
    Goes red if: giving `min_attempt_s` at all disables retries."""
    r, k, e, _fg = _preempt(stack, min_attempt_s=40)
    assert r.ok and r.text == "full", (r.failure, r.detail)
    assert k.slept == [10.0] and len(e.seen) == 3


def test_retry_after_plus_min_attempt_s_beyond_the_budget_hands_back(stack):
    """503 + Retry-After 2 (without `min_attempt_s` the library floor is 5s => 2 + 5 < 60, it retries; see the 503 case above). Caller says an attempt needs at least 100s
    => no wait, no attempt, returns `unavailable` + `retry_after_s=2` immediately. Goes red if: the backoff gate ignores `min_attempt_s`."""
    s, e = stack(("json", 503, {"error": {"message": "queue timeout"}}, {"Retry-After": "2"}), LS.ok_json("ready now"))
    k = LS.Kit()
    r = k.client(s.base_url).chat(MSGS, purpose="t.floor", max_tokens=50, budget_s=60, priority="interactive",
                                  min_attempt_s=100)
    assert not r.ok and r.failure == CL.FAIL_UNAVAILABLE and r.advice == CL.ADVICE_DEFER and r.retry_after_s == 2.0
    assert k.slept == [] and len(e.seen) == 1
    assert "would wait 2s to retry" in r.detail and "at least 100s" in r.detail


def test_a_backoff_that_overslept_does_not_start_an_attempt_under_min_attempt_s(stack):
    """429 without Retry-After => back off by the first `BACKOFF_S` (2s). Before sleeping, "wait 2s + one 50s attempt <= 60s left" held, but on waking it overslept by 10s
    (timer coalescing / a stalled machine) and only 48s remain => not started; returns the 429 failure with `retry_after_s` = those 2s (same as the pre-sleep gate). Without `min_attempt_s`
    the same scenario retries and succeeds. Clock and sleep are injected (engine speed does not affect the verdict).
    Goes red if: the post-wake gate only uses the library floor / when the post-wake gate stops it, the wait is lost (`retry_after_s` becomes None)."""
    def fake_io():
        now = [1000.0]
        slept = []

        def sleep(sec):
            slept.append(sec)
            now[0] += sec + 10.0                              # oversleep by 10s
        return dict(clock=lambda: now[0], sleep=sleep), slept
    busy = ("json", 429, {"error": {"message": "busy"}}, {})
    s, e = stack(busy, busy, LS.ok_json("ready now"))          # first run uses one 429; second run 429 -> retry -> ready now
    io, slept = fake_io()
    r = LS.Kit().client(s.base_url, **io).chat(MSGS, purpose="t.wake", max_tokens=50, budget_s=60,
                                               priority="interactive", min_attempt_s=50)
    assert not r.ok and r.failure == CL.FAIL_BUSY and r.advice == CL.ADVICE_DEFER and r.retry_after_s == 2.0
    assert slept == [2.0] and len(e.seen) == 1
    assert "at least 50s, only 48s left" in r.detail
    io2, slept2 = fake_io()
    r2 = LS.Kit().client(s.base_url, **io2).chat(MSGS, purpose="t.wake", max_tokens=50, budget_s=60,
                                                 priority="interactive")
    assert r2.ok and slept2 == [2.0] and len(e.seen) == 3


def test_401_rekey_attempt_is_not_held_to_min_attempt_s(stack):
    """The attempt after a 401 key refetch: the engine has computed nothing, only the library floor applies. Budget 60s, caller says at least 100s per attempt => still sent with the new key, succeeds.
    Goes red if: the key-refetch attempt is also held to `min_attempt_s` -> reports `auth` without ever sending the new key (`CONFIG_FAILURES`; a batch caller would stop this tick)."""
    s, e = stack(LS.ok_json("fine after key refetch"))
    k = LS.Kit(keys=("stale-key-1", LS.WORK_KEY))
    r = k.client(s.base_url).chat(MSGS, purpose="t.401", max_tokens=50, budget_s=60, priority="interactive",
                                  min_attempt_s=100)
    assert r.ok and r.text == "fine after key refetch", (r.failure, r.detail)
    assert k.key_calls == [False, True] and len(e.seen) == 1 and k.slept == []


def test_401_after_a_backoff_still_sends_the_new_key(direct):
    """First 503 backs off 2s (2 + 50 <= 60, normal retry), the retry gets 401; fetching the new key is slow (the caller's secret store is on another host, 15s here) => 43s left < 50s.
    The key-refetch attempt only uses the library floor => still sent with the new key and succeeds. Direct fake proxy (scripted 401, no key check); clock / sleep injected.
    Goes red if: the post-backoff gate (`min_attempt_s`) carries over to the key-refetch attempt -> reports `auth` without ever sending the new key."""
    now = [1000.0]
    calls = []

    def key(force=False):
        calls.append(force)
        if force:
            now[0] += 15.0
        return LS.WORK_KEY

    def sleep(sec):
        now[0] += sec
    e = direct(("json", 503, {"error": {"message": "queue timeout"}}, {"Retry-After": "2"}),
               ("json", 401, {"error": {"message": "key just rotated"}}, {}), LS.ok_json("ready now"))
    r = LS.Kit().client(e.base_url, key=key, clock=lambda: now[0], sleep=sleep).chat(
        MSGS, purpose="t.401late", max_tokens=50, budget_s=60, priority="interactive", min_attempt_s=50)
    assert r.ok and r.text == "ready now", (r.failure, r.detail)
    assert calls == [False, True] and len(e.seen) == 3
    assert [a["failure"] for a in r.attempts] == ["unavailable", "auth", "ok"]


def test_run_retry_is_held_to_min_attempt_s_too(stack):
    """The real caller (the harness's drafting) uses `run`: round one gets 503 + Retry-After 2, caller says at least 100s per attempt with a 60s budget => no retry, returned immediately (TRANSIENT).
    Goes red if: `run` does not pass `min_attempt_s` to its two `_call`s (only `chat` honors it)."""
    s, e = stack(("json", 503, {"error": {"message": "queue timeout"}}, {"Retry-After": "2"}), LS.ok_json("{}"))
    k = LS.Kit()
    r = k.client(s.base_url).run(MSGS, validate=lambda t: [], purpose="t.runfloor", max_tokens=50, budget_s=60,
                                 priority="interactive", min_attempt_s=100)
    assert not r.ok and r.failure == CL.FAIL_UNAVAILABLE and r.advice == CL.ADVICE_DEFER and r.retry_after_s == 2.0
    assert k.slept == [] and len(e.seen) == 1 and r.corrected == 0


def test_run_skips_the_correction_without_min_attempt_s_left(stack):
    """Round one is sent anyway (whether the first attempt fits is decided by the caller's `budget_s`); it fails validation and not enough time remains for an attempt (caller says at least 100s, budget 60s) => no correction,
    `invalid_output`, text cleared (same as failing after correction); the caller records round one's text inside `validate` (to archive it and only do the correction round next tick).
    Goes red if: the correction-round gate only uses the library floor / the invalid round-one text stays in `Result.text`."""
    s, e = stack(LS.ok_json("first draft"), LS.ok_json("second draft"))
    k = LS.Kit()
    seen = []

    def validate(t):
        seen.append(t)
        return [] if t == "second draft" else ["missing source"]
    r = k.client(s.base_url).run(MSGS, validate=validate, purpose="t.run", max_tokens=50, budget_s=60,
                                 priority="interactive", min_attempt_s=100)
    assert not r.ok and r.failure == CL.FAIL_INVALID_OUTPUT and r.corrected == 0 and r.problems == ["missing source"]
    assert len(e.seen) == 1 and r.text == "" and seen == ["first draft"]
    assert "not enough budget for a correction round" in r.detail and "at least 100s" in r.detail
    assert len(k.rows) == 1 and k.rows[0]["corrected"] == 0


@pytest.mark.parametrize("bad", [0, -1, True, "360", float("nan"), float("inf")])
def test_min_attempt_s_must_be_a_positive_finite_number(bad):
    """Goes red if: 0 / negatives / bools / strings / NaN / infinity are accepted (NaN makes every comparison False => the gate is useless). Raises before contacting the service."""
    c = LS.Kit().client("http://127.0.0.1:%d/v1" % LS.closed_port())
    kw = dict(purpose="ok", max_tokens=10, budget_s=10, priority="interactive", min_attempt_s=bad)
    with pytest.raises(ValueError):
        c.chat(MSGS, **kw)
    with pytest.raises(ValueError):
        c.run(MSGS, validate=lambda t: [], **kw)


def test_attempt_floor_keeps_the_library_floor():
    """Not given = library floor; smaller than the library floor = library floor (attempts that cannot finish are still not started); larger is used. Goes red if: a caller can push the floor below the library's."""
    assert CL.attempt_floor(None) == CL.MIN_ATTEMPT_S
    assert CL.attempt_floor(1) == CL.MIN_ATTEMPT_S
    assert CL.attempt_floor(360) == 360.0


# ══════════════════════ Round-one answer is empty (thinking ate the output cap) ══════════════════════

#: A thinking round: thinking wrote a passage, the answer wrote nothing, and the output cap was hit (`finish_reason=length`) -- most round-one entries in a 2026-11-06 drafting ledger looked like this.
_EMPTY_CUT = ("sse", LS.sse({"choices": [{"delta": {"reasoning_content": "First list the key points of each source item..."}}]},
                            {"choices": [{"delta": {}, "finish_reason": "length"}],
                             "usage": {"prompt_tokens": 30, "completion_tokens": 50}}))


def test_run_does_not_correct_an_empty_answer_cut_at_the_output_cap(stack):
    """The correction round's assistant turn is empty, effort and output cap unchanged => it will be cut again, wasting a whole engine round (300s in production). => no correction, straight to
    `invalid_output`; `validate` still gets round one's text (so the caller can decide "empty round one" and not archive it).
    Goes red if: an empty answer is still corrected (engine gets a second request) / validate is not called / the problem list says "write shorter" (no answer was written at all)."""
    s, e = stack(_EMPTY_CUT, LS.sse_text("corrected answer"))
    k = LS.Kit()
    seen = []

    def validate(t):
        seen.append(t)
        return [] if t.startswith("{") else ["not JSON"]
    r = k.client(s.base_url).run(MSGS, validate=validate, purpose="t.emptycut", max_tokens=50, budget_s=60,
                                 priority="background")
    assert not r.ok and r.failure == CL.FAIL_INVALID_OUTPUT and r.advice == CL.ADVICE_FALLBACK, (r.failure, r.detail)
    assert len(e.seen) == 1 and seen == [""] and r.corrected == 0 and r.text == ""
    assert r.problems[1:] == ["not JSON"] and "thinking used up the cap" in r.problems[0] and "50" in r.problems[0]
    assert "write shorter" not in r.problems[0]
    assert "not correcting" in r.detail
    assert len(k.rows) == 1 and k.rows[0]["corrected"] == 0 and k.rows[0]["finish_reason"] == "length"


def test_empty_cut_is_only_a_blank_answer_cut_at_the_cap():
    """The `empty_cut` criteria one by one: whitespace counts as empty; written text / normal finish / tool calls / failure do not count. The note blames thinking only when there is a reasoning part.
    Goes red if: no strip (a newline-only answer gets corrected) / tool calls ignored / thinking blamed without a reasoning part."""
    cut = dict(ok=True, finish_reason="length")
    assert CL.empty_cut(CL.Result(text="", **cut)) and CL.empty_cut(CL.Result(text=" \n\n", **cut))
    assert not CL.empty_cut(CL.Result(text="partial", **cut))
    assert not CL.empty_cut(CL.Result(ok=True, finish_reason="stop", text=""))
    call = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{"}}
    assert not CL.empty_cut(CL.Result(text="", tool_calls=[call], **cut))
    assert not CL.empty_cut(CL.Result(ok=False, finish_reason="length", text=""))
    with_think = CL._with_truncation(CL.Result(text="", reasoning="hmm...", **cut), ["not JSON"], 64)
    no_think = CL._with_truncation(CL.Result(text="", reasoning="", **cut), ["not JSON"], 64)
    assert "thinking" in with_think[0] and "64" in with_think[0] and with_think[1:] == ["not JSON"]
    assert "thinking" not in no_think[0] and "64" in no_think[0] and "write shorter" not in no_think[0]


def test_run_blanks_a_whitespace_only_cut_answer(stack):
    """Only a few newlines written before hitting the cap: still an empty answer (no correction), the returned `text` is cleared (⛔ invalid text is not handed out), `validate` gets those newlines as is.
    Goes red if: the empty-cut path does not clear `text`."""
    s, e = stack(("sse", LS.sse({"choices": [{"delta": {"reasoning_content": "hmm..."}}]},
                                {"choices": [{"delta": {"content": "\n\n"}, "finish_reason": "length"}]})), LS.sse_text("{}"))
    seen = []

    def validate(t):
        seen.append(t)
        return [] if t.startswith("{") else ["not JSON"]
    r = LS.Kit().client(s.base_url).run(MSGS, validate=validate, purpose="t.blankcut", max_tokens=50, budget_s=60,
                                        priority="background")
    assert not r.ok and r.failure == CL.FAIL_INVALID_OUTPUT and r.corrected == 0, (r.failure, r.detail)
    assert r.text == "" and seen == ["\n\n"] and len(e.seen) == 1


def test_run_still_corrects_an_empty_answer_that_was_not_cut(stack):
    """An empty answer that finished normally (`stop`) is not "thinking ate the cap"; no evidence that asking again would be empty => one normal correction round.
    Goes red if: any empty answer skips correction (finish_reason ignored)."""
    s, e = stack(LS.ok_json(""), LS.ok_json("{}"))
    r = LS.Kit().client(s.base_url).run(MSGS, validate=lambda t: [] if t.startswith("{") else ["not JSON"],
                                        purpose="t.empty", max_tokens=50, budget_s=60, priority="interactive")
    assert r.ok and r.text == "{}" and r.corrected == 1 and len(e.seen) == 2


def _tight(monkeypatch, *, base, decode=10.0):
    """Shrink the time constants to sub-second (the tests care about "which parts are added", not real seconds). The queue cap is shrunk in the fake proxy's capabilities."""
    monkeypatch.setattr(CL, "FIRST_BYTE_BASE_S", base)
    monkeypatch.setattr(CL, "DECODE_TPS_FLOOR", decode)


def test_admitted_at_the_end_of_the_queue_still_gets_a_full_prefill_window(direct, monkeypatch):
    """The proxy queued for 0.95s (queue cap 1.0 in capabilities) before admitting and replying; after admission the first byte takes another 0.2s (first-byte base 0.6).
    Hand-computed header-wait cap = 1.0 + 0.6 + 14/200 = 1.67 > 0.95.
    Goes red if: the header wait only gets `first_byte_timeout` (0.67s, eaten by the queue) / the queue cap is not read from server capabilities."""
    _tight(monkeypatch, base=0.6)
    e = direct(("delay", 0.95, 0.2, LS.sse_text("arrived")), queue_wait=1.0)
    r = LS.Kit().client(e.base_url).chat(MSGS, purpose="t.lateadmit", max_tokens=20, budget_s=30,
                                         priority="background")
    assert r.ok and r.text == "arrived", (r.failure, r.detail)


def test_non_stream_waits_for_the_whole_generation_not_just_the_first_byte(direct, monkeypatch):
    """Non-streaming: the engine replies only after generation. max_tokens=10, decode floor 10 tok/s => headers may take 1s more: 0.2 + 0.3 + 0.07 + 1.0 = 1.57 > 0.9.
    Goes red if: the non-streaming header wait excludes generation (0.57s) -> a whole answer arriving at 0.9s is judged a first-byte timeout."""
    _tight(monkeypatch, base=0.3)
    e = direct(("delay", 0.9, 0.0, LS.ok_json("whole")), queue_wait=0.2)
    r = LS.Kit().client(e.base_url).chat(MSGS, purpose="t.nonstream", max_tokens=10, budget_s=30,
                                         priority="interactive")
    assert r.ok and r.text == "whole", (r.failure, r.detail)


def test_queue_budget_header_is_what_is_left_after_the_engine_part(direct, monkeypatch):
    """Queue budget = remaining budget - time needed after admission (streaming: first byte; non-streaming: first byte + full generation). Hand-computed: budget 60, first-byte base 19.5
    (prefill floor set to almost infinitely fast, adding only a tiny amount) => streaming 40.4999… -> 40; non-streaming minus 80 / 8 = 10 => 30. Floored (better to queue less).
    Goes red if: the header is missing / the total budget is used as queue budget / non-streaming does not subtract generation."""
    monkeypatch.setattr(CL, "FIRST_BYTE_BASE_S", 19.5)
    monkeypatch.setattr(CL, "PREFILL_TPS_FLOOR", 1e12)
    monkeypatch.setattr(CL, "DECODE_TPS_FLOOR", 8.0)
    e = direct(LS.sse_text("x"), LS.ok_json("y"))
    c = LS.Kit().client(e.base_url, clock=lambda: 100.0)              # time does not move: remaining budget = given budget
    assert c.chat(MSGS, purpose="t.qb", max_tokens=80, budget_s=60, priority="background").ok
    assert c.chat(MSGS, purpose="t.qb", max_tokens=80, budget_s=60, priority="interactive").ok
    assert [s_["headers"]["x-qwen-max-queue-s"] for s_ in e.seen] == ["40", "30"]
    assert CL.queue_budget_s(5.0, 0, stream=True, max_tokens=1) == 0   # not enough budget for the post-admission part -> 0 (proxy answers 503 at once)


def test_the_proxy_honours_the_queue_budget_header(stack):
    """End to end: an interactive stream from gideon holds the engine's only slot; work's interactive request has a hand-computed queue budget = int(22.5 - (20 + 14/200 + 8/8)) = 1 second
    => the proxy queues for 1 second (not its own 10-second cap) and returns 503 + reason queue_timeout; the client's next retry has queue budget 0 -> immediate 503.
    Goes red if: the client omits / sends a wrong queue-budget header (proxy waits the full 10s, first attempt >= 10s) / the queue_timeout reason is lost."""
    rel = threading.Event()
    s, e = stack(("hold", LS.sse({"choices": [{"delta": {"content": "busy"}}]}, done=False), rel))
    holder = threading.Thread(target=lambda: LS.Kit(keys=(LS.GIDEON_KEY,)).client(s.base_url, caller="gideon").chat(
        MSGS, purpose="t.hold", max_tokens=20, budget_s=30, priority="interactive", stream=True))
    holder.start()
    try:
        assert e.got(1)
        r = LS.Kit().client(s.base_url).chat(MSGS, purpose="t.qwait", max_tokens=8, budget_s=22.5,
                                             priority="interactive")
    finally:
        rel.set()
        holder.join(30)
    assert not r.ok and r.failure == CL.FAIL_UNAVAILABLE and r.reason == "queue_timeout"
    assert r.stop_reason == "unavailable" and r.advice == CL.ADVICE_DEFER
    assert 0.9 <= r.attempts[0]["seconds"] < 5, r.attempts
    assert all(a.get("reason") == "queue_timeout" for a in r.attempts) and len(e.seen) == 1


# ══════════════════════ Pure functions ══════════════════════

def test_retry_after_parsing():
    assert CL.parse_retry_after("7") == 7.0
    assert CL.parse_retry_after("Wed, 21 Oct 2026 07:28:00 GMT", now=1792567650.0) == 30.0
    assert CL.parse_retry_after("soon") is None and CL.parse_retry_after(None) is None


def test_status_classification():
    got = {s: CL.classify_status(s) for s in (400, 401, 403, 404, 405, 409, 413, 415, 422, 429, 500, 502, 503, 504, 302)}
    assert got == {400: "bad_request", 401: "auth", 403: "forbidden", 404: "bad_request", 405: "bad_request",
                   409: "bad_request", 413: "bad_request", 415: "bad_request", 422: "bad_request", 429: "busy",
                   500: "server_error", 502: "unavailable", 503: "unavailable", 504: "unavailable",
                   302: "bad_response"}


def test_backoff_listens_to_retry_after_then_falls_back_to_the_sequence():
    assert [CL.backoff_s(i, None) for i in range(5)] == [2.0, 5.0, 15.0, 15.0, 15.0]
    assert CL.backoff_s(0, 9.5) == 9.5 and CL.backoff_s(3, -1) == 0.0


def test_first_byte_timeout_covers_the_measured_long_input_prefill():
    """Prefill slows with length (host measurement, 64K window: 42,712 tokens in 139.2s). The first-byte timeout must allow at least 1.5x the measurement.
    Hand-computed: 20 + 42712 / 200 = 233.56 >= 208.8. Goes red if: the floor speed is raised above 250 tok/s based on short-input measurements."""
    assert CL.first_byte_timeout(42712) >= 1.5 * 139.2
    assert CL.first_byte_timeout(400) == 22.0


def test_header_timeout_is_queue_wait_plus_the_engine_part():
    """Hand-computed: queue cap 10 + first byte (20 + 400/200) = 32; non-streaming adds 80 / 8 = 10 -> 42."""
    assert CL.header_timeout(400, stream=True, queue_wait_max_s=10.0, max_tokens=80) == 32.0
    assert CL.header_timeout(400, stream=False, queue_wait_max_s=10.0, max_tokens=80) == 42.0
    assert CL.after_admit_s(400, stream=False, max_tokens=80) == 32.0


def test_timeout_detail_names_the_cap_that_actually_fired():
    """Each wait = min(phase's own cap, remaining total budget); the message must name the one that actually ran out (expected strings hand-written).
    Goes red if: only the phase's own cap is considered (budget expiry reported as "no new data for 60s") / always blames the total budget / a tie is judged as the total budget."""
    td = CL.timeout_detail
    assert td(CL.WAIT_IDLE, stage_cap_s=60.0, left_s=0.4, spent_s=271.9, since_data_s=0.31) == \
        "total budget spent: stream was still producing (previous chunk 0.3s ago), request has run 271s"
    assert td(CL.WAIT_IDLE, stage_cap_s=60.0, left_s=300.0, spent_s=80.0, since_data_s=60.0) == "no new stream data for 60s mid-stream"
    assert td(CL.WAIT_IDLE, stage_cap_s=60.0, left_s=60.0, spent_s=80.0) == "no new stream data for 60s mid-stream"
    assert td(CL.WAIT_FIRST_BYTE, stage_cap_s=22.07, left_s=5.0, spent_s=595.2) == "total budget spent: still waiting for the first byte, request has run 595s"
    assert td(CL.WAIT_FIRST_BYTE, stage_cap_s=22.07, left_s=500.0, spent_s=22.1) == "timed out waiting for the first byte (22s)"
    assert td(CL.WAIT_HEADER, stage_cap_s=42.0, left_s=10.0, spent_s=590.0) == "total budget spent: still waiting for response headers, request has run 590s"
    assert td(CL.WAIT_HEADER, stage_cap_s=42.0, left_s=100.0, spent_s=42.3) == "timed out waiting for response headers (42s)"
    assert td(CL.WAIT_BODY, stage_cap_s=None, left_s=3.0, spent_s=597.0) == "total budget spent: still waiting for the full answer, request has run 597s"


def test_stream_error_fields():
    """An engine's own `{"error": "<text>"}` -> server_error (retryable); the proxy's kinds carry code / retry_after / reason."""
    assert CL.error_fields("generation failed") == (CL.FAIL_SERVER, None, "", "generation failed")
    assert CL.error_fields({"code": 429, "retry_after": 3})[:3] == (CL.FAIL_BUSY, 3.0, "")
    assert CL.error_fields({"code": 503, "retry_after": 10, "reason": "preempted", "message": "m"}) == (
        CL.FAIL_UNAVAILABLE, 10.0, "preempted", "m")
    assert CL.error_fields({"type": "overloaded_error", "message": "x"})[0] == CL.FAIL_UNAVAILABLE
    assert CL.error_fields({"code": True, "retry_after": -1})[:2] == (CL.FAIL_SERVER, None)


def test_sse_data_returns_complete_events_and_keeps_the_rest():
    out, rest = CL.sse_data(b"data: a\n\ndata: b\r\n\r\nevent: x\ndata: c")
    assert out == ["a", "b"] and rest == b"event: x\ndata: c"
    out2, rest2 = CL.sse_data(rest + b"\n\n: comment only\n\n")
    assert out2 == ["c"] and rest2 == b""


def test_ask_priority_follows_the_size_of_the_request():
    """(Ported from the harness's ask-CLI default-tier test, criteria only) Interactive requests do not preempt each other => only **short** ones go interactive. Hand-computed (interactive queue cap 10s,
    prefill floor 200, decode floor 8): output 5 -> 0.05 + 0.625 -> interactive; output 1500 -> 187.5 -> background;
    boundary 80 -> 10.0 -> interactive, 81 -> 10.125 -> background."""
    assert CL.ask_priority(10, 5, interactive_queue_wait_s=10.0) == "interactive"
    assert CL.ask_priority(10, 1500, interactive_queue_wait_s=10.0) == "background"
    assert CL.ask_priority(0, 80, interactive_queue_wait_s=10.0) == "interactive"
    assert CL.ask_priority(0, 81, interactive_queue_wait_s=10.0) == "background"


def test_stop_reason_covers_every_reason_the_server_can_send():
    """Every proxy machine reason (independent source: server `config.REASONS`) must map to a stop reason; preempted and queue timeout are both 503 and only it tells them apart.
    Goes red if: the server adds a reason the client does not follow / preempted is classified as unavailable / the fallback failure-class mapping is wrong."""
    assert set(SC.REASONS) == {"queue_full", "queue_timeout", "preempted", "restarting", "engine_down", "engine_cut",
                               "rate_limited", "search_failed", "search_inconclusive"}
    want = {"queue_full": "queue_full", "queue_timeout": "unavailable", "preempted": "preempted",
            "restarting": "unavailable", "engine_down": "unavailable", "engine_cut": "unavailable",
            "rate_limited": "queue_full", "search_failed": "error", "search_inconclusive": "error"}
    assert set(want) == set(SC.REASONS)
    for reason, stop in want.items():
        assert CL.stop_reason_of(ok=False, finish_reason="", failure="unavailable", reason=reason) == stop, reason
    by_failure = {"timeout": "timeout", "busy": "queue_full", "unavailable": "unavailable", "unreachable": "unavailable",
                  "disabled": "rejected", "no_key": "rejected", "forbidden": "rejected", "not_allowlisted": "rejected",
                  "auth": "rejected", "incompatible_server": "rejected", "vision_unsupported": "rejected",
                  "context_overflow": "rejected", "bad_request": "rejected", "server_error": "error",
                  "bad_response": "error", "invalid_output": "error", "search_failed": "error",
                  "search_inconclusive": "error"}
    assert set(by_failure) == set(CL.FAILURES)
    for failure, stop in by_failure.items():
        assert CL.stop_reason_of(ok=False, finish_reason="", failure=failure, reason="") == stop, failure
    assert CL.stop_reason_of(ok=True, finish_reason="length", failure="", reason="") == "truncated"
    assert CL.stop_reason_of(ok=True, finish_reason="tool_calls", failure="", reason="") == "complete"
    assert set(CL.STOP_REASONS) == {"complete", "truncated", "timeout", "preempted", "queue_full", "unavailable",
                                    "rejected", "error"}


def test_image_part_sniffs_the_format_and_refuses_what_it_cannot_name():
    p = CL.image_part(PNG_1x1)
    assert p["type"] == "image_url" and p["image_url"]["url"].startswith("data:image/png;base64,iVBORw0KGgo")
    assert CL.image_part(b"\xff\xd8\xff\xe0", mime="")["image_url"]["url"].startswith("data:image/jpeg;base64,")
    with pytest.raises(ValueError):
        CL.image_part(b"not an image")
    with pytest.raises(ValueError):
        CL.image_part(b"")
