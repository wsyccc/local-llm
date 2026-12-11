# -*- coding: utf-8 -*-
"""`local_llm.agent.pi.relay`: the local relay between Pi and the proxy. Ported from the dev harness's relay tests (new API:
`Relay(client, thinking=, priority=, log_path=)`; address / key / route to the proxy all come from `Client`; thinking field and priorities are read from server capabilities).

Starts a real relay; two kinds of upstream: 1) a direct fake proxy (`FakeEngine(caps=…)`, which sees the raw headers / body the relay sends); 2) real proxy -> fake engine (end to end).
Locks: the real key only appears in requests sent upstream and never in the ledger; the Pi side must carry this round's token; priority / thinking level pinned; over budget -> 400;
upstream 503 passed through as is (Pi judges retryability by message text). Each test states the "change that turns it red".
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.agent.pi import relay as RL  # noqa: E402

REAL_KEY = "sk-" + "work-REAL-KEY-should-never-be-logged"
SSE_TOOL = ("sse", LS.sse({"choices": [{"delta": {"tool_calls": [{"function": {"name": "browser_click", "arguments": ""}}]}}]},
                          {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                          {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 7}}))
BUSY = ("json", 503, {"error": {"message": "overloaded (HTTP 503, retry after 10s): preempted", "type": "overloaded_error",
                                "code": 503}}, {"Retry-After": "10"})
CUT = ("sse", LS.sse({"choices": [{"delta": {"content": "hi"}}]}, done=False))


def _post(relay, token, body):
    port = int(relay.base_url.split(":")[2].split("/")[0])
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request("POST", "/v1/chat/completions", body=json.dumps(body),
                  headers={"authorization": "Bearer %s" % token, "content-type": "application/json"})
        r = c.getresponse()
        return r.status, r.read().decode("utf-8", "replace"), {k.lower(): v for k, v in r.getheaders()}
    finally:
        c.close()


@pytest.fixture
def up(tmp_path):
    """Direct fake proxy (answers from a script)."""
    made = []

    def make(*script):
        e = LS.FakeEngine(script, caps=LS.caps_dict(tmp_path))
        made.append(e)
        return e
    yield make
    for e in made:
        e.close()


@pytest.fixture
def relay(tmp_path):
    """`relay(upstream URL, thinking=…, key=…)` -> a started relay (closed automatically at test end)."""
    made = []

    def make(base_url, *, thinking="medium", priority="background", key=None, kit=None):
        kit = kit or LS.Kit(keys=(REAL_KEY,))
        client = kit.client(base_url, **({"key": key} if key is not None else {}))
        r = RL.Relay(client, thinking=thinking, priority=priority, log_path=str(tmp_path / "relay.jsonl")).start()
        made.append(r)
        return r
    yield make
    for r in made:
        r.close()


def _log(tmp_path):
    return (tmp_path / "relay.jsonl").read_text(encoding="utf-8")


def test_key_swapped_in_memory_and_never_logged(up, relay, tmp_path):
    """Change that turns it red: the relay forwards Pi's token upstream as is / the ledger contains the request body or key / no priority header (header name read from server capabilities)."""
    u = up(SSE_TOOL)
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    st, text, _ = _post(r, r.token, {"model": "x", "stream": True,
                                     "messages": [{"role": "user", "content": "SECRET-PROMPT-TEXT"}]})
    assert st == 200 and "[DONE]" in text
    h = u.seen[0]["headers"]
    assert h["authorization"] == "Bearer %s" % REAL_KEY and h["x-qwen-priority"] == "background"
    log = _log(tmp_path)
    assert REAL_KEY not in log and r.token not in log and "SECRET-PROMPT-TEXT" not in log
    row = json.loads(log.splitlines()[-1])
    assert row["tool_calls"] == ["browser_click"] and row["usage"]["prompt_tokens"] == 120 and row["case"] == "TC-01"
    summ = r.summary()
    assert summ["totals"]["tool_calls"] == 1 and summ["totals"]["ok"] == 1 and summ["per_case"]["TC-01"]["requests"] == 1
    assert summ["priority"] == "background" and summ["upstream"] == u.base_url


def test_wrong_token_rejected_without_touching_upstream(up, relay):
    """Change that turns it red: the relay not checking Pi's token -> any local process can borrow the caller's key to call the model."""
    u = up(SSE_TOOL)
    r = relay(u.base_url)
    assert _post(r, "nope", {"stream": True})[0] == 401 and u.seen == []


def test_thinking_fields_written_top_level_and_max_tokens_capped(up, relay):
    """Change that turns it red: thinking level / output cap not pinned -> Pi's default level (high) reaches the engine and gets a 500; without the top-level switch "thinking on" is a no-op;
    forwarding chat_template_kwargs the engine ignores / Pi's own reasoning field; still sending the level field with thinking off (the level field alone turns thinking on)."""
    u = up(SSE_TOOL)
    r = relay(u.base_url, thinking="medium")
    r.begin_case("TC-01", max_requests=5, deadline=None)
    _post(r, r.token, {"stream": True, "reasoning_effort": "high", "max_tokens": 99999, "reasoning": {"effort": "high"},
                       "chat_template_kwargs": {"enable_thinking": False}})
    b = u.seen[0]["body"]
    assert b["enable_thinking"] is True and b["reasoning_effort"] == "medium"
    assert b["max_tokens"] == 8192 and "chat_template_kwargs" not in b and "reasoning" not in b
    assert isinstance(b["seed"], int)
    u2 = up(SSE_TOOL)
    off = relay(u2.base_url, thinking="off")
    off.begin_case("TC-02", max_requests=5, deadline=None)
    _post(off, off.token, {"stream": True, "reasoning_effort": "xhigh", "max_tokens": 100})
    b2 = u2.seen[0]["body"]
    assert b2["enable_thinking"] is False and "reasoning_effort" not in b2 and b2["max_tokens"] == 100


def test_every_pi_request_gets_its_own_seed_unless_pi_pinned_one(up, relay):
    """Identical requests without a seed produce identical output => Pi's retry (resending the same body) needs a new seed. Change that turns it red: the relay pinning one seed / not adding a seed /
    overwriting a seed Pi set itself."""
    u = up(SSE_TOOL)
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    same = {"stream": True, "messages": [{"role": "user", "content": "the same request"}]}
    _post(r, r.token, same)
    _post(r, r.token, same)
    _post(r, r.token, dict(same, seed=42))
    seeds = [s["body"]["seed"] for s in u.seen]
    assert seeds[0] != seeds[1] and seeds[2] == 42


def test_rewrite_body_pure():
    kw = dict(switch_field="enable_thinking", effort_field="reasoning_effort", efforts=("low", "medium", "xhigh"),
              ignored_fields=("chat_template_kwargs",))
    off = RL.rewrite_body({"reasoning_effort": "xhigh", "max_completion_tokens": 5, "chat_template_kwargs": {}},
                          thinking="off", seed=7, **kw)
    assert off == {"enable_thinking": False, "max_tokens": 8192, "seed": 7}
    on = RL.rewrite_body({"max_tokens": 300, "seed": 1}, thinking="xhigh", seed=7, max_tokens=1000, **kw)
    assert on == {"enable_thinking": True, "reasoning_effort": "xhigh", "max_tokens": 300, "seed": 1}
    with pytest.raises(ValueError):
        RL.rewrite_body({}, thinking="high", **kw)
    assert RL.levels(("low", "medium", "xhigh")) == ("off", "low", "medium", "xhigh")


def test_single_type_schema_by_hand():
    """The engine's streaming tool parser crashes when `type` is an array (agent.md section 6 item 1). Hand-written expectations:
    `["integer", "null"]` -> `"integer"`; `["null", "string"]` -> `"string"`; `["string"]` -> `"string"`; also fixed when nested in items / anyOf;
    `["string", "integer"]` cannot be reduced -> left as is and counted as "unfixable". Name the Break: only looking at the top level / mangling real unions / mutating the input."""
    schema = {"type": "object", "properties": {
        "n": {"type": ["integer", "null"]}, "s": {"type": ["null", "string"]}, "one": {"type": ["string"]},
        "xs": {"type": "array", "items": {"type": ["number", "null"]}},
        "pick": {"anyOf": [{"type": ["boolean", "null"]}, {"type": "string"}]},
        "mixed": {"type": ["string", "integer"]}}, "required": ["xs"]}
    before = json.dumps(schema, sort_keys=True)
    out, fixed, unions = RL.single_type_schema(schema)
    p = out["properties"]
    assert (p["n"]["type"], p["s"]["type"], p["one"]["type"]) == ("integer", "string", "string")
    assert p["xs"]["items"]["type"] == "number" and p["pick"]["anyOf"][0]["type"] == "boolean"
    assert p["mixed"]["type"] == ["string", "integer"] and (fixed, unions) == (5, 1)
    assert json.dumps(schema, sort_keys=True) == before, "pure function: input not mutated"
    assert out["required"] == ["xs"] and out["type"] == "object"


def test_rewrite_body_single_types_the_tools_and_keeps_the_rest():
    """Name the Break: rewrite_body leaving tools alone (Pi's nullable parameters reach the engine as is -> stream crash) / losing tool names, descriptions or non-function items."""
    kw = dict(switch_field="enable_thinking", effort_field="reasoning_effort", efforts=("medium",))
    tools = [{"type": "function", "function": {"name": "read", "description": "read a file",
                                               "parameters": {"type": "object", "properties": {
                                                   "offset": {"type": ["integer", "null"]}}}}},
             {"type": "custom", "name": "apply_patch"}]
    out = RL.rewrite_body({"tools": tools}, thinking="off", seed=1, **kw)
    t0 = out["tools"][0]["function"]
    assert t0["name"] == "read" and t0["description"] == "read a file"
    assert t0["parameters"]["properties"]["offset"] == {"type": "integer"}
    assert out["tools"][1] == {"type": "custom", "name": "apply_patch"}
    assert tools[0]["function"]["parameters"]["properties"]["offset"]["type"] == ["integer", "null"]


def test_request_budget_refuses_with_non_retryable_400(up, relay):
    """Change that turns it red: the per-case request budget not enforced -> burns on forever while the model loops; a number in the refusal message (matching Pi's 429/503 regex)."""
    u = up(SSE_TOOL)
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=1, deadline=None)
    assert _post(r, r.token, {"stream": True})[0] == 200
    st, text, _ = _post(r, r.token, {"stream": True})
    assert st == 400 and "budget" in text and len(u.seen) == 1
    assert not any(ch.isdigit() for ch in json.loads(text)["error"]["message"])
    r.begin_case("TC-02", max_requests=1, deadline=None)      # the next case counts from zero
    assert _post(r, r.token, {"stream": True})[0] == 200
    assert r.summary()["totals"]["refused"] == 1


def test_upstream_503_passed_through_verbatim(up, relay):
    """Change that turns it red: the relay swallowing / rewriting an upstream 503 -> Pi does not recognize "retryable" and the session dies on the first preemption."""
    u = up(BUSY)
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    st, text, hdr = _post(r, r.token, {"stream": True})
    assert st == 503 and "overloaded (HTTP 503" in text and hdr.get("retry-after") == "10"


def test_sse_digest_stream_finished_and_budget_verdict_pure():
    chunks = [b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"a"}}]}}]}\n\n',
              b'data: {"error":{"message":"boom"}}\n\n', b"data: [DONE]\n\n"]
    d = RL.sse_digest(chunks)
    assert d["tool_calls"] == ["a"] and d["error"] == "boom" and d["finish_reason"] == ""
    assert RL.stream_finished(chunks) and not RL.stream_finished([b'data: {"choices":[]}\n\n'])
    assert RL.budget_verdict(0, 1, None, 0) == ""
    assert "budget" in RL.budget_verdict(1, 1, None, 0)
    assert "wall-clock" in RL.budget_verdict(0, 5, 10.0, 11.0)
    assert RL.budget_verdict(99, 0, None, 0) == ""                 # limit 0 = no request-count limit


def test_midstream_upstream_break_emits_retryable_error_event(up, relay):
    """Change that turns it red: when the upstream stream breaks mid-way the relay only closes the connection -> Pi gets no retryable error and the session dies."""
    u = up(CUT)
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    st, text, _ = _post(r, r.token, {"stream": True})
    assert st == 200 and "overloaded (HTTP 503" in text, text


@pytest.mark.parametrize("said", ["the marker is written as [DONE]", "error"])
def test_answer_text_mentioning_the_end_marker_is_not_a_finished_stream(up, relay, said):
    """The answer text contains "[DONE]" / the lone word "error", then the upstream stream breaks before the end marker -- this stream did **not** finish, so the relay must append a retryable
    error event. Change that turns it red: the end criterion back to substring matching (`b"[DONE]" in tail` / `b'"error"' in tail`) -> no event appended, the Pi session dies."""
    u = up(("sse", LS.sse({"choices": [{"delta": {"content": said}}]}, done=False)))
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    st, text, _ = _post(r, r.token, {"stream": True})
    assert st == 200 and "overloaded (HTTP 503" in text, text


def test_read_idle_timeout_applies_after_the_response_head(up, relay, monkeypatch):
    """Upstream sent headers and one chunk, then went silent: the relay gives up after `READ_IDLE_S` and appends a retryable event. With `connection: close`, after getresponse
    `conn.sock` is None -- taking the socket from it to set a read timeout silently sets nothing, and the read timeout stays at the header-wait value (this test keeps the header wait at 300s and squeezes read idle to 0.3s).
    Change that turns it red: taking the socket from `conn.sock` after getresponse again -> upstream hangs 20s before breaking, and Pi times out first at 10s."""
    monkeypatch.setattr(RL, "READ_IDLE_S", 0.3)
    stuck = threading.Event()
    u = up(("hold", LS.sse({"choices": [{"delta": {"content": "hal"}}]}, done=False), stuck))
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    t0 = time.monotonic()
    try:
        st, text, _ = _post(r, r.token, {"stream": True})
    finally:
        stuck.set()
    assert st == 200 and "overloaded (HTTP 503" in text, text
    assert time.monotonic() - t0 < 8.0


def test_ledger_on_503_path_has_no_key_or_prompt(up, relay, tmp_path):
    """Change that turns it red: the non-200 path copying the upstream body into the ledger as is, leaking the key / prompt."""
    u = up(BUSY)
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    _post(r, r.token, {"stream": True, "messages": [{"role": "user", "content": "SECRET-PROMPT-TEXT"}]})
    log = _log(tmp_path)
    assert REAL_KEY not in log and "SECRET-PROMPT-TEXT" not in log and r.token not in log


def test_upstream_401_refetches_the_key_exactly_once(up, relay):
    """Key just rotated: first 401 -> force-refetch once and resend; a second 401 goes to Pi as is (never refetch forever)."""
    u = up(("json", 401, {"error": {"message": "invalid api key"}}, {}), SSE_TOOL)
    kit = LS.Kit(keys=("stale-key", REAL_KEY))
    r = relay(u.base_url, kit=kit)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    assert _post(r, r.token, {"stream": True})[0] == 200
    assert kit.key_calls == [False, True]
    assert [s["headers"]["authorization"] for s in u.seen] == ["Bearer stale-key", "Bearer " + REAL_KEY]
    u2 = up(("json", 401, {"error": {"message": "invalid api key"}}, {}))
    kit2 = LS.Kit(keys=("stale-1", "stale-2", "stale-3"))
    r2 = relay(u2.base_url, kit=kit2)
    r2.begin_case("TC-01", max_requests=5, deadline=None)
    assert _post(r2, r2.token, {"stream": True})[0] == 401
    assert kit2.key_calls == [False, True] and len(u2.seen) == 2


def test_caller_key_failure_is_answered_not_dropped(up, relay, tmp_path):
    """The caller's key is unavailable (KeyFile raises KeyError when permissions are too wide / the file is gone): the relay must answer Pi with a clear error.
    Change that turns it red: catching only OSError / RuntimeError -> KeyError crashes the handler thread and Pi only sees a dropped connection (retried as network jitter)."""
    def no_key(force=False):
        raise KeyError("key file /x/llm.key has permissions 0o644, too wide")
    u = up(SSE_TOOL)
    r = relay(u.base_url, key=no_key)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    st, text, _ = _post(r, r.token, {"stream": True})
    assert st == 401 and "caller key unavailable" in text and u.seen == []
    row = json.loads(_log(tmp_path).splitlines()[-1])
    assert row["status"] == 401 and "KeyError" in row["error"]


def test_start_refuses_thinking_or_priority_the_server_does_not_offer(up, tmp_path):
    """Thinking level / priority must be ones the server capabilities list (never hard-coded). Change that turns it red: not checking at relay start -> every request 500s on the engine / gets a 400 from the proxy."""
    u = up(SSE_TOOL)
    c = LS.Kit().client(u.base_url)
    for kw in (dict(thinking="high", priority="background"), dict(thinking="medium", priority="urgent")):
        rl = RL.Relay(c, log_path=str(tmp_path / "x.jsonl"), **kw)
        with pytest.raises(ValueError):
            rl.start()
        rl.close()
    with pytest.raises(ValueError):
        RL.Relay(c, thinking="off", priority="", log_path=str(tmp_path / "x.jsonl"))


def _post_and_forget(relay, body):
    """Send one in the background (it gets cut at relay shutdown: closed connection / no answer are both fine)."""
    def go():
        try:
            _post(relay, relay.token, body)
        except (OSError, http.client.HTTPException):
            pass
    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th


def test_close_cuts_the_request_still_waiting_upstream_and_books_it(up, relay):
    """After Pi is stopped by the wall clock / cancel, relay shutdown must cut requests still waiting on upstream (the proxy then dequeues queued ones and has the engine cancel running ones on the spot),
    and book this one before `close()` returns (as Pi disconnecting, not an upstream fault) -- it is only visible in a summary taken after close.
    Change that turns it red: close not closing in-flight upstream sockets (upstream keeps hanging, and the engine generates once it gets its turn; close waits the full CLOSE_DRAIN_S and the request is never booked) /
    the cut request booked as upstream unreachable (502) / returning without waiting for bookkeeping."""
    u = up(("hang_watch", 20))
    r = relay(u.base_url)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    _post_and_forget(r, {"stream": True})
    assert u.got(1)
    t0 = time.monotonic()
    r.close()
    took = time.monotonic() - t0
    assert u.gone_evt.wait(5) and u.gone == [0]              # upstream saw the relay hang up
    assert took < RL.CLOSE_DRAIN_S, took                       # did not wait out the shutdown window: the cut request was booked right away
    s = r.summary()
    assert s["totals"]["requests"] == 1 and s["totals"]["errors"] == 1
    assert s["last"] == {"status": None, "error": "%s: %s" % (RL.CLIENT_CLOSED, RL.RELAY_CLOSED)}


def test_request_caught_before_it_is_sent_is_not_sent_after_close(up, relay):
    """A request still fetching the caller's key (or connecting to the proxy) at shutdown: after waking up it must not be sent (check cancellation before starting new work,
    pitfall card docs/pitfalls/agent/cancel-flag-checked-only-in-wait-loops.md), and is still booked as Pi disconnecting.
    Change that turns it red: not checking "already cut" before sending -> the relay is closed yet still pushes a request into the proxy and the engine works for nothing."""
    gate, called = threading.Event(), threading.Event()

    def slow_key(force=False):
        called.set()
        gate.wait(10)
        return REAL_KEY
    u = up(SSE_TOOL)
    r = relay(u.base_url, key=slow_key)
    r.begin_case("TC-01", max_requests=5, deadline=None)
    _post_and_forget(r, {"stream": True})
    assert called.wait(5)
    closer = threading.Thread(target=r.close, daemon=True)
    closer.start()
    t_end = time.monotonic() + 5
    while not r._closing and time.monotonic() < t_end:         # wait until close marks in-flight requests as "cut" (waiting on state, never a fixed sleep)
        time.sleep(0.01)
    gate.set()
    closer.join(10)
    assert not closer.is_alive() and u.seen == []
    assert r.summary()["last"]["error"] == "%s: %s" % (RL.CLIENT_CLOSED, RL.RELAY_CLOSED)


def test_relay_end_to_end_through_the_real_proxy(tmp_path):
    """Pi-shaped request -> relay -> real proxy (checks the key, queues by priority) -> fake engine. Change that turns it red: the relay's priority header name / key / thinking field not matching what the real proxy
    and real engine accept (the proxy would 401 / book the caller's declared tier / the engine would not get the top-level switch)."""
    e = LS.FakeEngine([SSE_TOOL])
    s = LS.Stack(tmp_path, e)
    r = RL.Relay(LS.Kit().client(s.base_url), thinking="low", priority="interactive",
                 log_path=str(tmp_path / "relay.jsonl")).start()
    try:
        r.begin_case("TC-01", max_requests=3, deadline=None)
        st, text, _ = _post(r, r.token, {"model": "local/qwen", "stream": True,
                                         "messages": [{"role": "user", "content": "click the button"}]})
        assert st == 200 and "[DONE]" in text
        b = e.seen[0]["body"]
        assert b["enable_thinking"] is True and b["reasoning_effort"] == "low" and isinstance(b["seed"], int)
        assert e.seen[0]["headers"]["authorization"] == "Bearer " + LS.ENGINE_KEY      # the proxy swapped in the engine key
        assert s.usage_rows("work", 1)[0]["priority"] == "interactive"   # work's declared default is background: the proxy honoured the tier the relay sent
        assert r.summary()["totals"]["ok"] == 1
    finally:
        r.close()
        s.close()
        e.close()
